import os
import re
import json
import logging
from pathlib import Path
from threading import Event
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from download_base import BaseDownloadThread

# Домены из объявлений MangaHub: https://t.me/MangaHuber/13 и https://t.me/MangaHuber/16
HUB_DEFAULT = "minthub.one"
HUB_HOSTS = (HUB_DEFAULT, "inkyhub.one", "v5.mangahub.one", "mangahub.ru")
_legacy_disconnected = Event()


def hub_auth_host(domain):
    """Запоминаем переход со старого адреса на время работы приложения."""
    if domain not in HUB_HOSTS or (domain == "mangahub.ru" and _legacy_disconnected.is_set()):
        return HUB_DEFAULT
    return domain


def hub_cookie_path(host):
    if host not in HUB_HOSTS:
        raise ValueError("Неизвестный адрес MangaHub.")
    folder = Path(os.environ.get('LOCALAPPDATA', '')) / 'KirshMangaReader'
    filename = "mangahub_cookies.json" if host == "mangahub.ru" else f"mangahub_cookies_{host}.json"
    return folder / filename


class HubPageError(RuntimeError):
    """Сайт вернул отказ или страницу проверки вместо каталога/читалки."""


class HubPageMissing(HubPageError):
    """Отдельная страница отсутствует, остальные главы могут быть доступны."""


def _hub_page(response, host):
    """Даже при HTTP 200 вместо результатов поиска или глав может прийти проверка."""
    page = BeautifulSoup(response.content, 'html.parser')
    title = page.title.get_text(strip=True).lower() if page.title else ""
    if "о нет" in title and "anubis" in page.get_text(" ", strip=True).lower():
        raise HubPageError(f"{host}: доступ запрещён (Anubis). Сайт не отдал запрошенную страницу.")
    if ("проверяем, что вы не бот" in title or "making sure you're not a bot" in title
            or page.select_one('#anubis_challenge, script[src*="/.within.website/"]')):
        raise HubPageError(f"{host} требует проверки в браузере (Anubis). "
                           "Откройте «Войти в аккаунт» для этого сайта и повторите после проверки.")
    if response.status_code in (404, 410):
        raise HubPageMissing(f"{host}: страница недоступна (HTTP {response.status_code}).")
    if response.status_code != 200:
        raise HubPageError(f"{host}: сервер вернул HTTP {response.status_code}.")
    if page.find("input", attrs={"name": "confirm_age[_token]"}):
        raise HubPageError(f"{host} запрашивает подтверждение возраста в браузере.")
    return page


def hub_search_page(query):
    """Поиск через тот же домен и сохранённый сеанс, что и в загрузчике."""
    saved = [host for host in HUB_HOSTS if host == hub_auth_host(host) and hub_cookie_path(host).is_file()]
    loader = MangaHubDownloadThread(f"https://{HUB_DEFAULT}/", "")
    try:
        for host in sorted(saved, key=lambda h: hub_cookie_path(h).stat().st_mtime, reverse=True):
            loader._use_host(host)
            if loader._load_cookies():
                break
        else:
            loader._use_host(HUB_DEFAULT)
        page = loader._page("/search", params={"query": query})
        return page, loader.base
    finally:
        loader.session.close()


class MangaHubDownloadThread(BaseDownloadThread):
    """Читает серверный HTML MangaHub. Сессии разных доменов не смешиваются."""

    def __init__(self, url, dest_root, output_format="Папки с картинками", chapter_filter=None):
        super().__init__(url.rstrip('/'), dest_root, output_format=output_format, chapter_filter=chapter_filter)
        parsed = urlparse(self.url)
        if (parsed.scheme not in ("https", "http") or parsed.hostname not in HUB_HOSTS
                or parsed.username is not None or parsed.port not in (None, 443) or "\\" in self.url):
            raise ValueError("Нужна ссылка на официальный сайт MangaHub.")
        self._use_host(hub_auth_host(parsed.hostname))
        self.manga_name = None
        self.chapters = []
        self.empty_reason = ""
        self._manual_confirm = False

    def _use_host(self, host):
        self.domain = host
        self.base = f"https://{host}"
        # Сервер отдаёт HTML обычному HTTP-клиенту. Не представляемся браузером.
        self.headers = {"Referer": self.base + "/"}
        self._cookies_file = hub_cookie_path(host)
        self.session.cookies.clear()
        self._cookies_loaded = False

    def _set_cookies(self, cookies):
        for c in cookies:
            domain = (c.get("domain") or self.domain).lstrip(".").lower()
            if domain != self.domain and not (self.domain == "v5.mangahub.one" and domain == "mangahub.one"):
                continue
            self.session.cookies.set(c["name"], c["value"], domain=self.domain, secure=True,
                                     path=c.get("path") or "/", expires=c.get("expiry"))
        self._cookies_loaded = any(not c.is_expired() for c in self.session.cookies)
        return self._cookies_loaded

    def _load_cookies(self):
        if self._cookies_file.is_file():
            try:
                return self._set_cookies(json.loads(self._cookies_file.read_text(encoding="utf-8")))
            except (ValueError, KeyError, TypeError, OSError, AttributeError):
                logging.warning("Не удалось прочитать сеанс MangaHub для %s", self.domain)
        return False

    def _page(self, path, params=None):
        self.check_cancelled()
        try:
            response = self.session.get(self.base + path, params=params, headers=self.headers, timeout=(6, 20))
        except (requests.Timeout, requests.ConnectionError) as exc:
            # Новый официальный адрес нужен именно при обрыве связи со старым.
            # При отказе сайта или ошибке сертификата запросы не повторяем.
            tls = isinstance(exc, requests.exceptions.SSLError)
            if self.domain == "mangahub.ru" and (not tls or "UNEXPECTED_EOF_WHILE_READING" in str(exc)):
                _legacy_disconnected.set()
                self._use_host(HUB_DEFAULT)
                self._load_cookies()
                return self._page(path, params)
            reason = "ошибка TLS" if tls else "не удалось установить соединение"
            raise HubPageError(f"{self.domain}: {reason}.") from exc
        final_url = getattr(response, "url", None)
        if isinstance(final_url, str) and final_url:
            final = urlparse(final_url)
            if final.scheme != "https" or final.netloc != self.domain:
                raise HubPageError(f"{self.domain}: сайт перенаправил запрос на другой адрес.")
        return _hub_page(response, self.domain)

    def confirm_manual_auth(self):
        self._manual_confirm = True

    def _auth_via_browser(self):
        from browser_driver import launch_authenticated_browser

        self._cookies_loaded = False
        driver = None
        try:
            self.status.emit("Открываю браузер для авторизации...")
            driver, _ = launch_authenticated_browser(edge_only=self.edge_only)
            driver.set_page_load_timeout(30)
            driver.get(self.base + "/login")
            self.status.emit(f"Войдите на {self.domain}, затем нажмите «Я вошёл».")
            for _ in range(180):
                if self._cancel_event.wait(1):
                    return False
                current = urlparse(driver.current_url)
                if current.scheme != "https" or current.netloc != self.domain:
                    continue
                title = (driver.title or "").lower()
                if "проверяем, что вы не бот" in title or "о нет!" in title or "making sure you're not a bot" in title:
                    self._manual_confirm = False
                    continue
                cookies = driver.get_cookies()
                # Гостевые session/mhub_session выдаются до входа.
                confirmed = any(c.get("name", "").startswith(("remember_web", "auth_token")) for c in cookies)
                if not (confirmed or self._manual_confirm):
                    continue
                self._manual_confirm = False
                self.session.cookies.clear()
                if not self._set_cookies(cookies):
                    self.status.emit("Сайт ещё не выдал сеанс. Завершите вход и повторите подтверждение.")
                    continue
                self._cookies_file.parent.mkdir(parents=True, exist_ok=True)
                self._cookies_file.write_text(json.dumps(cookies), encoding="utf-8")
                self.status.emit("Сеанс сохранён")
                return True
            self.status.emit("Время ожидания входа истекло")
            return False
        except Exception as exc:
            self._cookies_loaded = False
            self.status.emit(f"Не удалось войти на {self.domain}.")
            logging.warning("Вход в MangaHub завершился с ошибкой %s", type(exc).__name__)
            return False
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass

    def get_manga_name(self, slug):
        page = self._page(f"/title/{slug}")
        h1 = page.find('h1', class_="mb-1") or page.find('h1')
        name = h1.get_text(strip=True) if h1 else slug
        self.manga_name = self.safe_name(re.sub(r'[×★✓✔✘®™©]', '_', name))

    def get_chapters(self, slug):
        page = self._page(f"/title/{slug}/chapters")

        # Строку главы ищем по <bookmark-progress item-id>, а не по классу обёртки:
        # класс сайт уже менял (detail-chapter → detail-item), и парсер находил 0 глав.
        # item-number — порядковый номер в списке (93 для «Том 10. Глава 71»), поэтому
        # годится для сортировки, а номер главы для имени папки берём из названия.
        chapters, seen = [], set()
        for bookmark in page.find_all('bookmark-progress', attrs={'item-id': True}):
            row = bookmark.find_parent(attrs={'data-item-number': True}) or bookmark.parent
            chapter_id = bookmark['item-id']
            if not chapter_id.isdigit() or chapter_id in seen:
                continue
            seen.add(chapter_id)
            order = bookmark.get('item-number') or (row.get('data-item-number') if row else None) or '0'

            a_tag = row.find('a', href=re.compile(r'^/read/\d+$')) if row else None
            title_text = " ".join(a_tag.get_text(" ", strip=True).split()) if a_tag else f"Глава {order}"
            vol_match = re.search(r'Том\s*(\d+)', title_text, re.I)
            vol = vol_match.group(1) if vol_match else '0'
            ch_match = re.search(r'Глава\s*(\d+(?:[.,]\d+)?)', title_text, re.I)
            num = ch_match.group(1).replace(',', '.') if ch_match else self.safe_name(order)

            try:
                order_key = float(order)
            except ValueError:
                order_key = 0.0
            chapters.append({'id': chapter_id, 'vol': vol, 'num': num, 'name': title_text, 'order': order_key})

        chapters.sort(key=lambda c: c['order'])  # страница отдаёт от новых глав к старым
        # У дополнительных материалов может быть тот же номер главы. В фильтре
        # сохраняем настоящий номер, различаем только пути на диске.
        used = set()
        for ch in chapters:
            key = ch['vol'], ch['num']
            ch['folder'] = ch['num'] if key not in used else f"{ch['num']}_{ch['id']}"
            used.add(key)
        self.chapters = chapters
        # Пустой список бывает и без всякой авторизации — например, «Главы удалены по
        # требованию правообладателя». Такое сообщение сайта показываем как есть.
        blank = page.select_one('sort-list .blankslate') or page.select_one('.blankslate')
        self.empty_reason = " ".join(blank.get_text(" ", strip=True).split()) if blank and not chapters else ""

    def _download_chapter_pages(self, chapter_id, folder):
        path = f"/read/{chapter_id}"
        page = self._page(path)
        scans = page.find_all('reader-scan')
        if not scans:
            return 0, 0

        saved = 0
        for i, scan in enumerate(scans, 1):
            self.check_cancelled()
            img = scan.find('img')
            src = (img.get('data-src') or img.get('src')) if img else None
            if not src:
                break
            src = urljoin(self.base + path, src)
            parsed = urlparse(src)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
                break
            ext = Path(parsed.path).suffix.lower()
            if ext not in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
                ext = '.jpg'

            for attempt in range(3):
                self.check_cancelled()
                try:
                    img_resp = requests.get(src, headers=self.headers, timeout=30)
                except requests.RequestException:
                    if attempt == 2:
                        raise
                else:
                    if img_resp.status_code == 200 and self.valid_image(img_resp.content):
                        (folder / f"{i:03d}{ext}").write_bytes(img_resp.content)
                        saved += 1
                        break
                    if img_resp.status_code in (401, 403, 451):
                        raise HubPageError(f"{parsed.hostname}: нет доступа к странице {i} (HTTP {img_resp.status_code}).")
                    if img_resp.status_code == 200:
                        # Так же различаем HTTP 200 с проверкой Anubis на CDN.
                        _hub_page(img_resp, parsed.hostname)
                        break
                    if img_resp.status_code != 429 and img_resp.status_code < 500:
                        break
                if attempt < 2:
                    self.wait_before_retry(1 + attempt)
            if saved < i:
                break
            if i < len(scans):
                self.wait_before_retry(0.2)

        return saved, len(scans)

    def _slug(self):
        match = re.fullmatch(r'/title/([a-zA-Z0-9_-]+)(?:/chapters)?/?', urlparse(self.url).path)
        return match.group(1) if match else ''

    def list_chapters(self):
        slug = self._slug()
        if not slug:
            raise ValueError(f"Нужна ссылка на страницу манги вида {self.base}/title/…")
        self._load_cookies()
        self.get_chapters(slug)
        if not self.chapters and self.empty_reason:
            raise RuntimeError(self.empty_reason)
        return [{"key": c['id'], "label": c['name'], "number": c['num']} for c in self.chapters]

    def _run_download(self):
        with self.download_workspace() as workspace:
            slug = self._slug()
            if not slug:
                self.error.emit(f"Нужна ссылка на страницу манги вида {self.base}/title/…")
                return

            self._load_cookies()
            self.status.emit("Получение информации о манге...")
            self.get_manga_name(slug)
            self.get_chapters(slug)

            if not self.chapters and self.empty_reason:
                self.error.emit(f"MangaHub: {self.empty_reason}")
                return

            if not self.chapters and not self._cookies_loaded:
                self.status.emit("Главы не найдены — возможно, нужна авторизация")
                if not self._wait_for_auth():
                    self.error.emit("Вход в MangaHub не выполнен.")
                    return
                self.get_chapters(slug)

            if not self.chapters:
                self.error.emit("Главы не найдены")
                return

            chapters = self.filter_chapters(self.chapters, lambda c: c['num'], lambda c: c['id'])
            if not chapters:
                self.error.emit(f"Не найдено: {self.describe_filter()}. На сайте главы "
                                f"{self.chapters[0]['num']}–{self.chapters[-1]['num']}.")
                return

            manga_path = self.output_path(self.manga_name)

            chapter_folders = []
            failed_chapters = []
            total = len(chapters)
            for idx, ch in enumerate(chapters, 1):
                self.check_cancelled()
                self.progress.emit(idx, total, ch['name'])
                self.status.emit(f"Скачивание: {ch['name']}")

                chapter_folder = workspace / f"vol{ch['vol']}" / ch['folder']
                chapter_folder.mkdir(parents=True, exist_ok=True)

                try:
                    saved, pages = self._download_chapter_pages(ch['id'], chapter_folder)
                except HubPageMissing as exc:
                    failed_chapters.append(f"{ch['name']}: {exc}")
                    continue
                except HubPageError as exc:
                    if not chapter_folders:
                        raise
                    failed_chapters.append(f"{ch['name']}: {exc}")
                    failed_chapters.extend(c["name"] for c in chapters[idx:])
                    break
                except requests.RequestException as e:
                    logging.warning("MangaHub: %s: %s", ch['name'], type(e).__name__)
                    failed_chapters.append(ch['name'])
                    continue
                if not self.publish_chapter(manga_path, chapter_folder, saved, pages):
                    failed_chapters.append(f"{ch['name']} ({saved}/{pages} стр.)")
                else:
                    chapter_folders.append(chapter_folder)

                if idx < total:
                    self.wait_before_retry(0.3)

            self.check_cancelled()
            if not chapter_folders:
                sample = ", ".join(failed_chapters[:3])
                self.error.emit(f"Не удалось полностью скачать ни одной главы. {sample}")
                return

            if failed_chapters:
                sample = "; ".join(failed_chapters[:5]) + ("…" if len(failed_chapters) > 5 else "")
                self.warning.emit(f"Не скачалось {len(failed_chapters)} из {total} глав ({sample}). "
                                  "Остальное скачано — повторите скачивание позже для недостающих глав.")

            if self.output_format == "CBZ (архив)":
                self.status.emit("Упаковка в CBZ...")
                manga_path = self.pack_chapters_to_cbz(
                    self.output_path(f"{self.manga_name}.cbz"),
                    chapter_folders,
                    lambda folder: f"{folder.parent.name}/{folder.name}"
                )

            self.downloaded.emit(self.manga_name, str(manga_path))
