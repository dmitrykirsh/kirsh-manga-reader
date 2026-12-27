"""Сборка скачанной манги (папки с картинками) в EPUB или PDF.

Загрузчики складывают главы в папки: vol<N>/<глава> (MangaLib, MangaHub, ReadManga)
или Ch_<NNN> (Com-X). Любая папка, где есть картинки, считается главой; порядок —
естественная сортировка путей. EPUB — обычный zip с XHTML, PDF — через
QPdfWriter с добавлением закладок в pikepdf.
"""
import os
import re
import uuid
import html
import tempfile
import zipfile
import datetime

from natsort import natsorted, ns
from PyQt6.QtCore import QBuffer, QByteArray, QFile, QIODevice, QMarginsF, QRectF, QSizeF
from PyQt6.QtGui import QGuiApplication, QImage, QImageReader, QPageLayout, QPageSize, QPainter, QPdfWriter

from app.constants import VALID_EXTENSIONS
from app.image_utils import load_image_bounded

# Форматы, которые EPUB-читалки обязаны понимать; остальное перекодируем в JPEG.
EPUB_NATIVE = {b'jpeg': ('.jpg', 'image/jpeg'), b'png': ('.png', 'image/png'), b'gif': ('.gif', 'image/gif')}
PDF_MAX_PT = 14000  # предел размера страницы PDF — 14400 pt (200 дюймов)


class ExportCancelled(Exception):
    pass


def chapter_label(rel):
    parts = [p for p in re.split(r'[\\/]', rel) if p and p != '.']
    if not parts:
        return "Глава 1"
    m = re.fullmatch(r'Ch_0*(\d+)', parts[-1])
    if m:
        return f"Глава {m.group(1)}"
    if len(parts) >= 2:
        v = re.fullmatch(r'vol(.+)', parts[-2])
        if v:
            return f"Том {v.group(1)}, глава {parts[-1]}"
    return " / ".join(parts)


def collect_chapters(folder):
    """[(название главы, [пути к страницам])] в порядке чтения."""
    found = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith('.') and not d.endswith('.part')]
        pages = natsorted(f for f in files if f.lower().endswith(VALID_EXTENSIONS))
        if pages:
            found.append((os.path.relpath(root, folder), [os.path.join(root, f) for f in pages]))
    # 7.25 идёт перед 7.5, в отличие от сортировки отдельных групп цифр.
    ordered = natsorted(found, key=lambda c: c[0].replace(',', '.'), alg=ns.FLOAT)
    return [(chapter_label(rel), pages) for rel, pages in ordered]


def export_book(folder, out_path, title, fmt, progress=None, should_stop=None):
    """fmt: "EPUB" или "PDF". progress(done, total) — по страницам. Возвращает out_path."""
    chapters = collect_chapters(folder)
    if not chapters:
        raise RuntimeError("в папке нет картинок")
    if fmt not in ("EPUB", "PDF"):
        raise ValueError(f"неизвестный формат книги: {fmt}")
    # Временные файлы лежат на том же диске. При ошибке или отмене не трогаем
    # старую книгу и не удаляем чужой файл с расширением .part.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(out_path)), prefix=".kirsh-export-") as work:
        tmp = os.path.join(work, "book.part")
        if fmt == "PDF":
            raw_pdf = os.path.join(work, "pages.part")
            _export_pdf(chapters, raw_pdf, title, progress, should_stop)
            _add_pdf_bookmarks(chapters, raw_pdf, tmp, should_stop)
        else:
            _export_epub(chapters, tmp, title, progress, should_stop)
        total = sum(len(pages) for _, pages in chapters)
        _tick(progress, should_stop, total, total)
        os.replace(tmp, out_path)
    return out_path


def _check_cancel(should_stop):
    if should_stop and should_stop():
        raise ExportCancelled()


def _tick(progress, should_stop, done, total):
    _check_cancel(should_stop)
    if progress:
        progress(done, total)


def _read_page(path):
    with open(path, 'rb') as f:
        raw = f.read()
    image = load_image_bounded(raw)
    if image.isNull():
        raise RuntimeError(f"не удалось прочитать страницу {path}")
    return raw, image


# ------------------------------------------------------------------ PDF

def _export_pdf(chapters, out_path, title, progress, should_stop):
    if not isinstance(QGuiApplication.instance(), QGuiApplication):
        raise RuntimeError("для записи PDF требуется запущенное приложение Qt")
    pages = [p for _, ps in chapters for p in ps]
    device = QFile(out_path)
    if not device.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(device.errorString())
    writer = QPdfWriter(device)
    writer.setCreator("Kirsh Manga Reader")
    writer.setTitle(title)
    writer.setResolution(72)  # 1 пиксель картинки = 1 пункт страницы
    painter = QPainter()
    try:
        for i, path in enumerate(pages, 1):
            _tick(progress, should_stop, i - 1, len(pages))
            _, img = _read_page(path)
            w, h = float(img.width()), float(img.height())
            k = min(1.0, PDF_MAX_PT / max(w, h))  # длинные вебтун-страницы ужимаем до предела PDF
            w, h = w * k, h * k
            # QPageSize хранит размер в книжной ориентации — широкие страницы задаём через Landscape.
            if w > h:
                layout = QPageLayout(QPageSize(QSizeF(h, w), QPageSize.Unit.Point, "", QPageSize.SizeMatchPolicy.ExactMatch),
                                     QPageLayout.Orientation.Landscape, QMarginsF(0, 0, 0, 0))
            else:
                layout = QPageLayout(QPageSize(QSizeF(w, h), QPageSize.Unit.Point, "", QPageSize.SizeMatchPolicy.ExactMatch),
                                     QPageLayout.Orientation.Portrait, QMarginsF(0, 0, 0, 0))
            if not writer.setPageLayout(layout):
                raise RuntimeError(f"недопустимый размер страницы {path}")
            if not (painter.begin(writer) if i == 1 else writer.newPage()):
                raise RuntimeError(f"не удалось создать страницу PDF {i}")
            painter.drawImage(QRectF(0, 0, w, h), img)
        if not painter.end() or not device.flush() or device.error() != QFile.FileError.NoError:
            raise OSError(f"не удалось записать PDF: {device.errorString()}")
    finally:
        if painter.isActive():
            painter.end()
        device.close()


def _add_pdf_bookmarks(chapters, source, target, should_stop):
    # QPdfWriter не умеет записывать оглавление. pikepdf копирует потоки
    # изображений без повторного сжатия и без загрузки всей книги в память.
    import pikepdf
    _check_cancel(should_stop)
    with pikepdf.open(source, attempt_recovery=False) as pdf:
        with pdf.open_outline() as outline:
            start = 0
            for name, pages in chapters:
                outline.root.append(pikepdf.OutlineItem(name, start))
                start += len(pages)
            if start != len(pdf.pages):
                raise RuntimeError("не все страницы записаны в PDF")
        pdf.save(target, progress=lambda _: _check_cancel(should_stop))


# ------------------------------------------------------------------ EPUB

def _image_bytes(path):
    """(байты, расширение, mime, ширина, высота) — с перекодированием в JPEG, если формат не родной для EPUB."""
    raw, img = _read_page(path)
    # Загрузчик может сохранить WebP или PNG как .jpg. MIME и расширение
    # для EPUB определяем по содержимому, размер — до масштабирования Qt.
    source = QBuffer()
    source.setData(raw)
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(source)
    native = EPUB_NATIVE.get(bytes(reader.format()))
    if native:
        size = reader.size()
        return raw, *native, size.width(), size.height()
    buf = QByteArray()
    dev = QBuffer(buf)
    dev.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.convertToFormat(QImage.Format.Format_RGB888).save(dev, "JPEG", 90):
        raise RuntimeError(f"не удалось преобразовать страницу {path} в JPEG")
    dev.close()
    return bytes(buf), '.jpg', 'image/jpeg', img.width(), img.height()


_PAGE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ru" lang="ru">
<head>
<meta charset="UTF-8"/>
<title>{title}</title>
<meta name="viewport" content="width={w}, height={h}"/>
<style>html, body {{ margin: 0; padding: 0; }} img {{ display: block; width: 100%; height: 100%; object-fit: contain; }}</style>
</head>
<body><img src="../images/{img}" alt=""/></body>
</html>
"""


def _export_epub(chapters, out_path, title, progress, should_stop):
    total = sum(len(ps) for _, ps in chapters)
    book_id = f"urn:uuid:{uuid.uuid4()}"
    esc_title = html.escape(title)
    manifest, spine, toc = [], [], []
    n = 0
    with zipfile.ZipFile(out_path, 'w') as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n'
                   '</container>\n', compress_type=zipfile.ZIP_DEFLATED)
        for ch_title, pages in chapters:
            first_in_chapter = True
            for path in pages:
                _tick(progress, should_stop, n, total)
                raw, ext, mime, w, h = _image_bytes(path)
                n += 1
                img_name, page_name = f"p{n:05d}{ext}", f"p{n:05d}.xhtml"
                z.writestr(f"OEBPS/images/{img_name}", raw, compress_type=zipfile.ZIP_STORED)
                z.writestr(f"OEBPS/pages/{page_name}",
                           _PAGE.format(title=esc_title, w=w, h=h, img=img_name), compress_type=zipfile.ZIP_DEFLATED)
                props = ' properties="cover-image"' if n == 1 else ''
                manifest.append(f'<item id="img{n}" href="images/{img_name}" media-type="{mime}"{props}/>')
                manifest.append(f'<item id="pg{n}" href="pages/{page_name}" media-type="application/xhtml+xml"/>')
                spine.append(f'<itemref idref="pg{n}"/>')
                if first_in_chapter:
                    toc.append((html.escape(ch_title), f"pages/{page_name}"))
                    first_in_chapter = False
        nav_items = "\n".join(f'<li><a href="{href}">{t}</a></li>' for t, href in toc)
        z.writestr("OEBPS/nav.xhtml",
                   '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
                   '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ru" lang="ru">\n'
                   f'<head><meta charset="UTF-8"/><title>{esc_title}</title></head>\n'
                   f'<body><nav epub:type="toc" id="toc"><h1>{esc_title}</h1><ol>\n{nav_items}\n</ol></nav></body>\n</html>\n',
                   compress_type=zipfile.ZIP_DEFLATED)
        nav_points = "\n".join(
            f'<navPoint id="np{i}" playOrder="{i}"><navLabel><text>{t}</text></navLabel><content src="{href}"/></navPoint>'
            for i, (t, href) in enumerate(toc, 1))
        z.writestr("OEBPS/toc.ncx",
                   '<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
                   f'<head><meta name="dtb:uid" content="{book_id}"/></head>\n'
                   f'<docTitle><text>{esc_title}</text></docTitle>\n<navMap>\n{nav_points}\n</navMap>\n</ncx>\n',
                   compress_type=zipfile.ZIP_DEFLATED)
        modified = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        z.writestr("OEBPS/content.opf",
                   '<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="ru"'
                   ' prefix="rendition: http://www.idpf.org/vocab/rendition/#">\n'
                   '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
                   f'<dc:identifier id="bookid">{book_id}</dc:identifier>\n'
                   f'<dc:title>{esc_title}</dc:title>\n<dc:language>ru</dc:language>\n'
                   f'<meta property="dcterms:modified">{modified}</meta>\n'
                   '<meta property="rendition:layout">pre-paginated</meta>\n'
                   '<meta property="rendition:spread">none</meta>\n'
                   '<meta name="cover" content="img1"/>\n'
                   '</metadata>\n<manifest>\n'
                   '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>\n'
                   '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
                   + "\n".join(manifest) +
                   '\n</manifest>\n<spine toc="ncx">\n' + "\n".join(spine) + '\n</spine>\n</package>\n',
                   compress_type=zipfile.ZIP_DEFLATED)
