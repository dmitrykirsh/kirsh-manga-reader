import os
import re
import time
import random
import json
import logging
import tempfile
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from download_base import BaseDownloadThread, DownloadCancelled

# В меню входа только сайты с общей страницы https://3.grouple.co/.
GROUP_DOMAINS = [
    "a.zazaza.me", "1.seimanga.me", "1.selfmanga.live", "2.mintmanga.one",
    "web.usagi.one",
]
# Части имён хостов этой сети: зеркала с номером/другой зоной (3.readmanga.ru и т.п.)
# в GROUP_DOMAINS не перечислить заранее. Другие сайты той же федерации (mose.live —
# сериалы, librebook — книги) на другом движке, их загрузчик не понимает.
GROUP_HOST_PARTS = ("readmanga", "mintmanga", "seimanga", "selfmanga", "zazaza", "usagi")
GROUP_LOGIN_HOSTS = ("3.grouple.co", "grouple.co")
LOGIN_PATHS = ("/login", "/login/auth", "/internal/auth", "/internal/auth/login")
GROUP_PORTAL = "https://3.grouple.co/"
MINT_HOST = "2.mintmanga.one"
PORTAL_SITES = (MINT_HOST, "web.usagi.one")
MINT_LOGIN_COOKIES = ("remember_me", "JSESSIONID")


def is_group_domain(domain):
    """Хост сети ReadManga/MintManga, который понимает GroupDownloadThread."""
    labels = (domain or "").lower().rstrip('.').split('.')
    return (len(labels) >= 2 and labels[-2] in GROUP_HOST_PARTS and
            all(re.fullmatch(r'[a-z0-9-]+', part) for part in labels))


def group_login_domain(domain):
    """Старые адреса остаются допустимыми в ссылках на мангу. Вход — на текущем сайте."""
    host = (domain or "").lower().rstrip(".")
    return {"readmanga.live": "a.zazaza.me", "mintmanga.live": "2.mintmanga.one"}.get(host, host)


def _catalog_url(domain):
    # Официальное меню GroupLe ведёт на каталог MintManga, у остальных — на главную.
    return f"https://{domain}/list" if domain == MINT_HOST else f"https://{domain}/"


def group_cookies(cookies, host, *, imported=False):
    """Проверяем домен и срок действия. У старых импортов только name/value."""
    if not isinstance(cookies, list):
        return []
    selected = []
    for cookie in cookies:
        if (not isinstance(cookie, dict) or not isinstance(cookie.get("name"), str)
                or not cookie["name"] or not isinstance(cookie.get("value"), str)):
            continue
        domain = str(cookie.get("domain") or "").lower().lstrip(".")
        if not domain and imported:
            domain = host
        if not is_group_domain(domain) or (domain != host and not host.endswith("." + domain)):
            continue
        # Настройки статистики и защиты сайта не являются частью входа.
        if cookie["name"].startswith(("_ym_", "__ddg")):
            continue
        expiry = cookie.get("expiry", cookie.get("expirationDate"))
        if expiry is not None:
            try:
                expiry = int(float(expiry))
            except (TypeError, ValueError, OverflowError):
                continue
            if expiry <= time.time():
                continue
            cookie = dict(cookie, expiry=expiry)
        selected.append(cookie)
    return selected


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ChapterUnavailable(RuntimeError):
    """Сайт явно сообщил, что страницы главы недоступны."""


class ReaderUnavailable(ChapterUnavailable):
    """Без сеанса или браузера нельзя открыть и остальные главы."""


class GroupDownloadThread(BaseDownloadThread):
    """Загрузчик для ReadManga/MintManga и их зеркал.

    Список глав, название манги и сами страницы главы (скрипт
    rm_h.readerInit) находятся в серверном HTML. На MintManga список страниц
    берём из штатной читалки в браузере с сеансом этого сайта.
    """

    def __init__(self, url, dest_root, output_format="Папки с картинками", chapter_filter=None):
        url = url.rstrip('/')
        super().__init__(url, dest_root, output_format=output_format, chapter_filter=chapter_filter)
        self.domain = urlparse(url).netloc.lower()
        self.headers = {
            "accept": "*/*",
            "cache-control": "no-cache",
            "connection": "keep-alive",
            "referer": _catalog_url(self.domain),
            "User-Agent": USER_AGENT,
        }
        self.manga_name = None
        self.links = []

        self._cookies_dir = Path(os.environ.get('LOCALAPPDATA', '')) / 'KirshMangaReader'
        self._cookies_dir.mkdir(parents=True, exist_ok=True)
        self._cookies_file = self._cookies_file_for(self.domain)
        self._cookies_loaded = False
        self._asked_auth = False
        self._reader = None
        self._mint_login = []
        self._mint_chapters = {}

    def _cookies_file_for(self, domain):
        safe_domain = re.sub(r'[^a-zA-Z0-9.]', '_', domain)
        return self._cookies_dir / f'group_cookies_{safe_domain}.json'

    def _site_cookies(self, cookies, *, imported=False):
        return group_cookies(cookies, self.domain, imported=imported)

    def _apply_cookies(self, cookies):
        # После повторного входа заменяем старый сеанс целиком.
        if self.domain in self.session.cookies.list_domains():
            self.session.cookies.clear(domain=self.domain)
        self._mint_login = [c for c in cookies if self.domain == MINT_HOST and
                            c["name"] in MINT_LOGIN_COOKIES and c["value"]]
        for c in cookies:
            self.session.cookies.set(c['name'], c['value'], domain=self.domain,
                                     path=c.get('path') or '/', secure=bool(c.get('secure')),
                                     expires=c.get("expiry"))
        self._cookies_loaded = bool(cookies)

    def _load_cookies(self):
        if self._cookies_file.exists():
            try:
                with open(self._cookies_file, 'r', encoding='utf-8') as f:
                    cookies = self._site_cookies(json.load(f), imported=True)
                self._apply_cookies(cookies)
                return self._cookies_loaded
            except Exception as e:
                logging.error(f"Не удалось загрузить куки {self.domain}: {e}")
        return False

    def confirm_manual_auth(self):
        """Вызывается из UI (кнопка "Я вошёл — продолжить"), когда
        автоматическое определение куки авторизации не сработало."""
        self._manual_confirm = True

    def _at_site(self, driver):
        current = urlparse(driver.current_url)
        return (current.scheme == "https" and current.netloc.lower() == self.domain
                and current.path.rstrip('/') not in LOGIN_PATHS)

    def _save_cookies(self, cookies):
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._cookies_dir, delete=False)
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(cookies, handle)
            os.replace(temp_path, self._cookies_file)
        finally:
            temp_path.unlink(missing_ok=True)
        self._apply_cookies(cookies)

    @staticmethod
    def _visible_element(driver, selector):
        return next((el for el in driver.find_elements('css selector', selector) if el.is_displayed()), None)

    @staticmethod
    def _click_link(driver, link):
        before = set(driver.window_handles)
        new_tab = link.get_attribute("target") == "_blank"
        link.click()
        for _ in range(10 if new_tab else 1):
            opened = [handle for handle in driver.window_handles if handle not in before]
            if opened:
                driver.switch_to.window(opened[-1])
                return
            if new_tab:
                time.sleep(0.1)

    def _menu_link(self, driver, selector, menu):
        link = self._visible_element(driver, selector)
        if link:
            return link
        toggle = self._visible_element(driver, menu)
        if toggle:
            toggle.click()
        for _ in range(15):
            if self._cancel_requested:
                return None
            time.sleep(0.1)
            link = self._visible_element(driver, selector)
            if link:
                return link
        return None

    def _open_catalog(self, driver):
        # Прямой заход на MintManga и Usagi иногда возвращает 404.
        # Выбираем ссылку из меню «Наши сайты», затем обычную кнопку «Вход».
        driver.get(GROUP_PORTAL)
        destination = _catalog_url(self.domain).rstrip('/')
        link = self._menu_link(driver, f'a[href="{destination}"], a[href="{destination}/"]',
                               '.nav-header__main-menu [data-bs-toggle]')
        if link is None:
            return False
        self._click_link(driver, link)
        return self._at_site(driver)

    def _open_login(self, driver):
        if self.domain not in PORTAL_SITES:
            driver.get(f"https://{self.domain}/internal/auth")
            return
        if not self._open_catalog(driver):
            self.status.emit(f"В меню «Наши сайты» выберите {self.domain}, затем «Вход».")
            return
        button = self._menu_link(driver, 'a[href="/internal/auth"]', '[data-bs-target="#nav-account-menu"]')
        if button and self._at_site(driver):
            self._click_link(driver, button)

    def _auth_via_browser(self):
        """Штатная ссылка входа ведёт через GroupLe и возвращает браузер на сайт манги."""
        from browser_driver import launch_authenticated_browser

        self._manual_confirm = False
        self._cookies_loaded = False
        driver = None
        try:
            if not is_group_domain(self.domain):
                raise ValueError("Неизвестный домен ReadManga.")
            self.domain = group_login_domain(self.domain)
            self._cookies_file = self._cookies_file_for(self.domain)
            self.status.emit("Открываю браузер для авторизации...")
            driver, _ = launch_authenticated_browser(edge_only=self.edge_only)
            self.status.emit(f"Войдите через GroupLe и дождитесь возврата на {self.domain}.")
            self._open_login(driver)
            for _ in range(180):
                if self._cancel_requested:
                    self.status.emit("Авторизация отменена")
                    return False
                time.sleep(1)
                if not driver.window_handles:
                    self.status.emit("Окно браузера закрыто. Авторизация отменена.")
                    return False
                # Окно входа может сменить несколько доменов. Ни на GroupLe, ни на
                # странице внешнего провайдера не читаем куки даже по ручному подтверждению.
                if not self._at_site(driver):
                    if self._manual_confirm:
                        self.status.emit(f"Сначала завершите вход и вернитесь на {self.domain}.")
                        self._manual_confirm = False
                    continue

                # В HTML одновременно присутствуют обе панели. Признак входа —
                # видимость панели аккаунта после инициализации страницы.
                guest = driver.find_elements('css selector', '.nav-header-btns[data-ui-view-show="guest"]')
                account = driver.find_elements('css selector', '.nav-header-btns[data-ui-view-hide="guest"]')
                if any(node.is_displayed() for node in guest):
                    if self._manual_confirm:
                        self.status.emit(f"На {self.domain} ещё не выполнен вход.")
                        self._manual_confirm = False
                    continue
                if not any(node.is_displayed() for node in account):
                    if not self._manual_confirm:
                        continue
                    # При узком окне панель может быть свёрнута. У гостя и на
                    # странице ошибки нет заполненной ссылки на свой профиль.
                    profile = driver.find_elements('css selector', '.nav-header-profile a[href*="/user/"]')
                    if not profile:
                        self.status.emit(f"Не вижу профиль на {self.domain}. Проверьте, завершён ли вход.")
                        self._manual_confirm = False
                        continue
                if not self._at_site(driver):
                    continue
                cookies = self._site_cookies(driver.get_cookies())
                if not cookies or not self._at_site(driver):
                    continue
                if self._cancel_requested:
                    return False
                self._save_cookies(cookies)
                self.status.emit(f"Вход на {self.domain} выполнен.")
                return True
            self.status.emit("Время ожидания входа истекло.")
            return False
        except Exception as exc:
            closed = ("no such window", "target window", "disconnected", "invalid session id")
            if any(reason in str(exc).lower() for reason in closed):
                self.status.emit("Окно браузера закрыто. Авторизация отменена.")
            else:
                logging.warning("Не удалось войти на %s: %s", self.domain, type(exc).__name__)
                self.status.emit("Не удалось завершить вход в браузере.")
                self.error.emit(f"Не удалось войти на {self.domain}. Повторите вход.")
            return False
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass

    def _adopt_redirect(self, resp):
        """Некоторые из GROUP_DOMAINS — уже мёртвые алиасы, сайт сам
        редиректит их на реально работающее зеркало (например
        2.mintmanga.one -> 1.seimanga.me). requests это делает прозрачно,
        но дальше нужно строить ссылки на главы уже от реального домена,
        а не от изначально введённого."""
        new_url = resp.url.rstrip('/')
        if new_url != self.url:
            if not is_group_domain(urlparse(new_url).netloc):
                raise RuntimeError("Перенаправление за пределы сети ReadManga.")
            logging.info(f"{self.url} перенаправлен на {new_url}, использую его для дальнейших запросов")
            self.url = new_url
            domain = urlparse(self.url).netloc
            if self.domain != domain:
                self.domain = domain
                self._cookies_file = self._cookies_file_for(domain)
                self._cookies_loaded = self._load_cookies()
            self.headers["referer"] = _catalog_url(self.domain)

    def _site_page(self, url, *, allow_auth=False, **kwargs):
        """Для общедоступных серий достаточно гостевого сеанса."""
        self.check_cancelled()
        headers = self.headers if url == self.url else {**self.headers, "referer": self.url}
        resp = self.session.get(url, headers=headers, **kwargs)
        final = urlparse(resp.url or url)
        login = final.path.rstrip('/') in LOGIN_PATHS
        if not is_group_domain(final.netloc) and not (
            final.scheme == "https" and final.netloc in GROUP_LOGIN_HOSTS and login
        ):
            raise ChapterUnavailable("Перенаправление за пределы сети ReadManga.")
        if resp.status_code == 401 or login:
            if not allow_auth or self._asked_auth:
                raise ChapterUnavailable(f"Для доступа к этой манге войдите на {self.domain}.")
            self._asked_auth = True
            self.status.emit(f"Сайт {self.domain} запросил вход.")
            if not self._wait_for_auth():
                raise ChapterUnavailable("Вход в ReadManga не выполнен.")
            return self._site_page(url, **kwargs)
        if resp.status_code == 403:
            raise ChapterUnavailable("Сайт отказал в доступе (HTTP 403). Проверьте вход и доступность главы.")
        return resp

    def get_chapter_links(self, *, allow_auth=False):
        resp = self._site_page(self.url, allow_auth=allow_auth, timeout=15)
        if resp.status_code != 200:
            raise RuntimeError(f"Сервер вернул {resp.status_code}")
        self._adopt_redirect(resp)
        page = BeautifulSoup(resp.content, 'html.parser')
        title_div = page.find('div', class_="py-1")
        name = title_div.text.strip() if title_div else "Unknown"
        self.manga_name = self.safe_name(name)
        links = [
            link['href']
            for div in page.find_all('div', class_="chapters")
            for link in div.find_all('a', class_="chapter-link", href=True)
            if is_group_domain(urlparse(urljoin(self.url, link['href'])).netloc)
        ]
        links.reverse()
        self.links = list(dict.fromkeys(links))

    @staticmethod
    def _parse_vol_chapter(link):
        """Разбирает ссылку на главу вида "/slug/vol1/12" или "/slug/12"
        (не у всех манг есть тома) на номер тома и номер главы."""
        parts = [p for p in urlparse(link).path.split('/') if p]
        tail = parts[1:]  # без слага манги
        if len(tail) >= 2 and re.match(r'^vol\d+$', tail[0]):
            vol = re.sub(r'^\D+', '', tail[0]) or '0'
            ch = tail[1]
        elif tail:
            vol, ch = '0', tail[0]
        else:
            vol, ch = '0', '0'
        return vol, BaseDownloadThread.safe_name(ch)

    def list_chapters(self):
        self._load_cookies()
        self.get_chapter_links()
        result = []
        for link in self.links:
            vol, ch = self._parse_vol_chapter(link)
            result.append({"key": link, "label": f"Том {vol} · Глава {ch}", "number": ch})
        return result

    @staticmethod
    def _page_urls(script_text, chapter_url):
        match = re.search(r"rm_h\.readerInit\(.*?\);", script_text, re.DOTALL)
        params = match.group(0) if match else script_text
        # При недоступности страниц сервер может подставить /static/deleted1.png.
        # Если пропустить такой элемент, неполная глава заменит целую в CBZ.
        if re.search(r'/static/deleted\d*\.png\b', params, re.I):
            raise ChapterUnavailable("сайт вернул заглушки вместо страниц главы")
        # В readerInit страницы представлены тройками либо полными записями
        # [сервер, '', путь, ширина, высота, отдельная ссылка для обычной читалки].
        entries = re.findall(r"""\[\s*'([^']*)'\s*,\s*'[^']*'\s*,\s*"([^"]*)"([^\]]*)\]""", params)
        if not entries:
            raise ChapterUnavailable("не удалось распознать список страниц главы")
        urls = []
        for base, path, extra in entries:
            alternate_match = re.search(r"^\s*,\s*\d+\s*,\s*\d+\s*,\s*'([^']*)'", extra)
            alternate = alternate_match[1] if alternate_match else ''
            if not path and not alternate:
                raise ChapterUnavailable("не указан адрес страницы главы")
            src = urljoin(chapter_url, alternate or (base + path))
            parsed = urlparse(src)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ChapterUnavailable("некорректный адрес страницы главы")
            # Как preparePicUrl в штатной читалке: у one-way.work картинка
            # запрашивается по её пути. У других CDN параметры остаются частью адреса.
            if parsed.hostname == "one-way.work" or parsed.hostname.endswith(".one-way.work"):
                src = parsed._replace(query="", fragment="").geturl()
            urls.append(src)
        return urls

    def _close_reader(self):
        driver, self._reader = self._reader, None
        self._mint_chapters.clear()
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                logging.debug("Не удалось закрыть браузер MintManga")

    def _mint_auth(self):
        self._close_reader()
        if self._asked_auth:
            raise ReaderUnavailable("MintManga не распознал вход. Обновите сеанс через GroupLe.")
        self._asked_auth = True
        self.status.emit("Войдите на MintManga через GroupLe для открытия главы.")
        if not self._wait_for_auth() or not self._mint_login:
            raise ReaderUnavailable("Вход в MintManga не завершён.")

    def _open_mint_reader(self):
        from browser_driver import launch_headless_browser

        self.status.emit("Открываю читалку MintManga…")
        # В Windows для карточки MintManga предпочитаем Edge. В Chrome при
        # недоступности resmm.one-way.work видны главы, но не работают их ссылки.
        if os.name == "nt" and not self.edge_only:
            try:
                driver = launch_headless_browser(edge_only=True)
            except Exception:
                self.check_cancelled()
                driver = launch_headless_browser()
        else:
            driver = launch_headless_browser(edge_only=self.edge_only)
        self._reader = driver
        driver.set_page_load_timeout(35)
        if not self._open_catalog(driver):
            raise ReaderUnavailable("Каталог MintManga не открылся через GroupLe.")
        self.check_cancelled()
        for cookie in self._mint_login:
            self.check_cancelled()
            if not self._at_site(driver):
                raise ReaderUnavailable("MintManga перенаправил браузер на другой сайт.")
            # Без domain браузер заменит гостевой JSESSIONID текущего хоста.
            # С domain останутся два одноимённых cookie и сайт покажет гостя.
            driver.add_cookie({k: v for k, v in cookie.items()
                               if k in ("name", "value", "path", "expiry", "secure", "httpOnly")})
        # Обычный путь читателя — из каталога в карточку, затем в главу.
        if urlparse(self.url).scheme != "https" or urlparse(self.url).netloc != MINT_HOST:
            raise ReaderUnavailable("Нужна ссылка HTTPS на карточку MintManga.")
        self.check_cancelled()
        driver.get(self.url)
        if not self._at_site(driver):
            raise ReaderUnavailable("MintManga не открыл карточку манги.")
        # После загрузки карточки MintManga обновляет href в списке глав.
        # Исходный адрес из HTML может вести на набор одинаковых заглушек.
        # Ссылки берём у сайта целиком, только для этого сеанса браузера.
        for poll in range(60):
            self.check_cancelled()
            links = driver.execute_script("""
                const chapters = [...document.querySelectorAll('div.chapters a.chapter-link[href]')];
                const ready = chapters.filter(a => !a.matches('.cp-l:not(.hprocessed)'));
                if (!arguments[0] && ready.length !== chapters.length) return [];
                return ready.map(a => a.href);
            """, poll == 59)
            if links:
                break
            self.wait_before_retry(0.2)
        if not self._at_site(driver):
            raise ReaderUnavailable("MintManga перенаправил браузер при загрузке глав.")
        for link in links:
            dest = urlparse(link)
            if dest.scheme == "https" and dest.netloc == MINT_HOST:
                self._mint_chapters[dest.path.rstrip("/")] = link
        if not self._mint_chapters:
            raise ReaderUnavailable("Список глав MintManga не загрузился в браузере.")

    def _mint_page_urls(self, full_url):
        """Один браузер на загрузку. Читаем только список страниц открытой главы."""
        expected = urlparse(full_url)
        if expected.scheme != "https" or expected.netloc != MINT_HOST or self.domain != MINT_HOST:
            raise ChapterUnavailable("Ссылка главы ведёт за пределы MintManga.")
        try:
            while True:
                self.check_cancelled()
                if self._reader is None:
                    self._open_mint_reader()
                driver = self._reader
                chapter = self._mint_chapters.get(expected.path.rstrip("/"))
                if not chapter:
                    raise ChapterUnavailable("Нет ссылки на эту главу в карточке MintManga")
                driver.get(chapter)
                self.check_cancelled()
                current = urlparse(driver.current_url)
                if current.scheme != "https" or current.netloc not in (MINT_HOST, *GROUP_LOGIN_HOSTS):
                    raise ReaderUnavailable("Переход за пределы MintManga.")
                if current.path.rstrip('/') in LOGIN_PATHS:
                    self._mint_auth()
                    continue
                if current.netloc != MINT_HOST or current.path.rstrip("/") != expected.path.rstrip("/"):
                    raise ChapterUnavailable("MintManga открыл другую страницу вместо главы.")
                status = driver.execute_script("return performance.getEntriesByType('navigation')[0]?.responseStatus || 0")
                if status == 401:
                    self._mint_auth()
                    continue
                if status >= 400:
                    raise ChapterUnavailable(f"MintManga не открыл главу (HTTP {status})")
                # Вне readerInit может быть скрытая картинка с предупреждением.
                # Список берём только из параметров читалки текущей главы.
                script = driver.execute_script("""
                    return Array.from(document.scripts)
                        .find(s => s.textContent.includes('rm_h.readerInit('))?.textContent || '';
                """)
                if script:
                    return self._page_urls(script, driver.current_url)
                if self._visible_element(driver, '.nav-header-btns[data-ui-view-show="guest"]'):
                    self._mint_auth()
                    continue
                raise ChapterUnavailable("MintManga не показал страницы. Проверьте доступ к главе в браузере.")
        except (ChapterUnavailable, DownloadCancelled):
            raise
        except Exception as exc:
            logging.warning("Не удалось открыть читалку MintManga: %s", type(exc).__name__)
            raise ReaderUnavailable("Не удалось открыть читалку MintManga в браузере. Проверьте вход и соединение.") from exc

    def _http_page_urls(self, full_url):
        script_text = None
        for attempt in range(4):
            self.check_cancelled()
            try:
                resp = self._site_page(full_url, allow_auth=True, params={"mtr": "true"}, timeout=20)
                # В ответах HTTP 404 тоже встречается список страниц с заглушками.
                if "rm_h.readerInit" in resp.text:
                    script_text = resp.text
                    full_url = resp.url or full_url
                    break
                if resp.status_code in (404, 410):
                    raise ChapterUnavailable(f"глава недоступна на сайте (HTTP {resp.status_code})")
                logging.warning(f"Глава {full_url}: HTTP {resp.status_code} (попытка {attempt + 1}/4)")
            except requests.RequestException as e:
                logging.warning(f"Глава {full_url}: ошибка запроса {e} (попытка {attempt + 1}/4)")
            if attempt < 3:
                self.wait_before_retry(2.5)

        if not script_text:
            return []

        return self._page_urls(script_text, full_url)

    def _download_chapter_pages(self, full_url, chapter_folder):
        page_urls = self._mint_page_urls(full_url) if self.domain == MINT_HOST else self._http_page_urls(full_url)
        image_headers = {
            "User-Agent": USER_AGENT,
            "Referer": urljoin(full_url, "/"),
            "Accept": "image/webp,image/png,image/jpeg,image/*;q=0.8,*/*;q=0.5",
        }

        saved = 0
        for i, src in enumerate(page_urls, 1):
            # У ссылок есть query-параметры (?t=...&h=...) — расширение нужно
            # брать из пути, а не из хвоста строки, иначе "png?t=..." не
            # распознаётся и всё сохраняется как .jpg.
            ext = src.split("?")[0].split(".")[-1][:4].lower()
            if ext not in ("jpg", "jpeg", "png", "webp", "gif"):
                ext = "jpg"

            for attempt in range(10):
                self.check_cancelled()
                try:
                    resp = requests.get(src, headers=image_headers, timeout=30)

                    if resp.status_code in (429, 522):
                        time.sleep(1)
                        continue

                    if resp.status_code in (401, 403):
                        raise ChapterUnavailable(f"сервер изображений отказал в доступе (HTTP {resp.status_code})")
                    if resp.status_code != 200 or not self.valid_image(resp.content):
                        logging.warning("Страница %s: HTTP %s, нет изображения", i, resp.status_code)
                        break

                    (chapter_folder / f"{i}.{ext}").write_bytes(resp.content)
                    saved += 1
                    time.sleep(random.uniform(0.25, 0.35))
                    break
                except (IncompleteRead, requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.ConnectionError):
                    # Обрыв соединения на середине скачивания — сервер картинок
                    # (sei/mm.one-way.work) время от времени рвёт соединение,
                    # со второй попытки обычно отдаёт файл целиком.
                    time.sleep(0.5)
                except requests.RequestException as e:
                    logging.error("Ошибка скачивания страницы %s: %s", i, type(e).__name__)
                    break

        return saved, len(page_urls)

    def _run_download(self):
        try:
            self._download_volumes()
        finally:
            self._close_reader()

    def _download_volumes(self):
        with self.download_workspace() as workspace:
            self._load_cookies()
            self.status.emit("Получение информации о манге...")
            try:
                self.get_chapter_links(allow_auth=True)
            except ChapterUnavailable as exc:
                self.error.emit(str(exc))
                return

            if not self.links:
                self.error.emit("Не удалось найти главы")
                return

            all_links = self.links
            links = self.filter_chapters(all_links, lambda l: self._parse_vol_chapter(l)[1], lambda l: l)
            if not links:
                first, last = self._parse_vol_chapter(all_links[0])[1], self._parse_vol_chapter(all_links[-1])[1]
                self.error.emit(f"Не найдено: {self.describe_filter()}. На сайте главы {first}–{last}.")
                return

            manga_path = self.output_path(self.manga_name)

            # Как и у MangaLib, собираем отдельный архив для каждого тома.
            volumes = {}
            failed_chapters = []
            skipped = 0
            total = len(links)
            for idx, link in enumerate(links, 1):
                self.check_cancelled()
                vol, ch = self._parse_vol_chapter(link)
                chapter_name = f"Том {vol} Глава {ch}"
                self.progress.emit(idx, total, chapter_name)
                self.status.emit(f"Скачивание: {chapter_name}")

                full_url = urljoin(self.url, link)
                chapter_folder = workspace / f"vol{vol}" / ch
                chapter_folder.mkdir(parents=True, exist_ok=True)

                try:
                    saved, total_pages = self._download_chapter_pages(full_url, chapter_folder)
                except ReaderUnavailable as exc:
                    failed_chapters.append(f"{chapter_name} ({exc})")
                    skipped = total - idx
                    break
                except ChapterUnavailable as exc:
                    failed_chapters.append(f"{chapter_name} ({exc})")
                    continue
                if not self.publish_chapter(manga_path, chapter_folder, saved, total_pages):
                    failed_chapters.append(f"{chapter_name} ({saved}/{total_pages} стр.)")
                else:
                    volumes.setdefault(vol, []).append(chapter_folder)

            if not volumes:
                sample = "; ".join(failed_chapters[:3])
                self.error.emit(f"Не удалось полностью скачать ни одной главы. {sample}. "
                                "Проверьте ссылку и доступность глав на сайте.")
                return

            if failed_chapters:
                sample = "; ".join(failed_chapters[:5]) + ("…" if len(failed_chapters) > 5 else "")
                self.warning.emit(f"Не скачалось {len(failed_chapters) + skipped} из {total} глав ({sample}). "
                                   "Остальное скачано — попробуйте повторить скачивание позже для недостающих глав.")

            if self.output_format == "CBZ (архив)":
                self.status.emit("Упаковка в CBZ...")
                for vol, folders in volumes.items():
                    self.pack_chapters_to_cbz(
                        manga_path / f"vol{vol}.cbz",
                        folders,
                        lambda folder: f"Глава {folder.name}"
                    )

            self.check_cancelled()
            self.downloaded.emit(self.manga_name, str(manga_path))
