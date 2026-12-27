"""Контроллер загрузки манги и авторизации на сайтах — для QML-диалогов."""

import os
import re
import json
import logging
import math
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from PyQt6.QtCore import pyqtSignal, pyqtSlot, QTimer, QStandardPaths
from PyQt6.QtWidgets import QApplication, QFileDialog

from comx_downloader import ComXDownloadThread, is_comx_url
from group_downloader import (GroupDownloadThread, GROUP_DOMAINS, MINT_HOST, MINT_LOGIN_COOKIES,
                              group_cookies, group_login_domain, is_group_domain)
from mangabuff_downloader import MangaBuffDownloadThread
from mangahub_downloader import HUB_HOSTS, MangaHubDownloadThread, hub_auth_host, hub_cookie_path
from mangalib_downloader import MangaLibDownloadThread
import book_export
import comx_webview
import site_search
from app.ui.base import Bag, P
from app.ui.network import qml_image_url
from app.ui.tasks import run_async

MANGALIB_DOMAINS = ("mangalib.me", "mangalib.org", "hentailib.me", "hentailib.org", "shlib.life", "slashlib.me")
SITES = ["MangaLib", "Com-X.life", "ReadManga/MintManga", "MangaHub.ru", "MangaBuff"]
# Загрузчики умеют только CBZ и папки; EPUB/PDF собираются из папок после скачивания.
EXPORT_FORMATS = ("EPUB", "PDF")
DATA = Path(os.environ.get('LOCALAPPDATA', '')) / 'KirshMangaReader'
LIB_LOGIN_HOSTS = ("mangalib.me", "mangalib.org")

# В обычный браузер передаём только фиксированные адреса, без данных сеанса.
SITE_LINKS = {
    "MangaLib": [("MangaLib", "https://mangalib.me/ru"),
                 ("Зеркало .org", "https://mangalib.org/ru"),
                 ("HentaiLib", "https://kz.hentailib.me/ru"),
                 ("SlashLib", "https://v2.shlib.life/ru")],
    "ReadManga/MintManga": [("ReadManga", "https://a.zazaza.me/"),
                            ("SeiManga", "https://1.seimanga.me/"),
                            ("SelfManga", "https://1.selfmanga.live/"),
                            ("MintManga и Usagi", "https://3.grouple.co/")],
    "MangaHub.ru": [("minthub.one", "https://minthub.one/"), ("inkyhub.one", "https://inkyhub.one/")],
    "Com-X.life": [("Com-X", "https://com-x.life/")],
    "MangaBuff": [("MangaBuff", "https://mangabuff.ru/")],
}


class MangaLibLoginError(RuntimeError):
    """Причина, которую можно показать в интерфейсе без адресов и параметров OAuth."""


def _mangalib_login_step(driver):
    page = urlparse(driver.current_url)
    if page.scheme != "https" or page.username is not None or page.port not in (None, 443):
        return None
    manga = page.hostname in LIB_LOGIN_HOSTS
    if not manga and page.hostname not in ("auth.lib.social", "auth.hentaicdn.org",
                                            "oauth.vk.com", "oauth.vk.ru", "id.vk.com", "id.vk.ru"):
        return None
    if manga and "1020" in driver.title:
        raise MangaLibLoginError("MangaLib отклонил подключение (код 1020). Проверьте исключения VPN для сайта и повторите вход.")
    if driver.execute_script("return location.protocol === 'chrome-error:' || location.protocol === 'edge-error:'"):
        raise MangaLibLoginError(f"Браузер не смог открыть {page.hostname}. Проверьте подключение и повторите вход.")
    if not manga:
        return None
    # При переходе между вкладками или редиректе ещё раз проверяем origin в самом документе.
    token = driver.execute_script("""
        if (!['https://mangalib.me', 'https://mangalib.org'].includes(location.origin)) return null;
        try { return JSON.parse(localStorage.getItem('auth'))?.token?.access_token || null; }
        catch { return null; }
    """)
    return token if isinstance(token, str) else None


def _open_mangalib(driver, preferred=""):
    """Запасной адрес только при сетевой ошибке до начала входа."""
    from selenium.common.exceptions import TimeoutException, WebDriverException

    hosts = sorted(LIB_LOGIN_HOSTS, key=lambda host: host != preferred)
    for host in hosts:
        try:
            driver.get(f"https://{host}/")
            code = driver.execute_script("return performance.getEntriesByType('navigation')[0]?.responseStatus || 0")
            if code not in (502, 503, 504):
                return
        except WebDriverException as exc:
            if not isinstance(exc, TimeoutException) and not re.search(
                    r"ERR_(?:CONNECTION_(?:CLOSED|RESET|TIMED_OUT)|NAME_NOT_RESOLVED|TIMED_OUT)\b", str(exc)):
                raise
    raise MangaLibLoginError("Сейчас не открываются ни mangalib.me, ни mangalib.org. Попробуйте позже.")


def _wait_for_mangalib_login(driver, seconds=300):
    import time
    from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, WebDriverException

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            token = _mangalib_login_step(driver)
            if token:
                return token
        except (InvalidSessionIdException, NoSuchWindowException):
            raise MangaLibLoginError("Окно входа закрылось до завершения авторизации MangaLib.") from None
        except WebDriverException:
            # Документ может смениться во время перехода от VK обратно на MangaLib.
            pass
        time.sleep(1)
    raise MangaLibLoginError("Время ожидания входа истекло. Войдите заново и дождитесь возврата на MangaLib.")


def parse_cookie_file(raw):
    """[{"name","value"}] из JSON-списка (Cookie-Editor) или Netscape cookies.txt."""
    raw = raw.strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            cookies = [{k: c[k] for k in ("name", "value", "domain", "path", "secure", "expiry", "expirationDate") if k in c} for c in data
                       if isinstance(c, dict) and "name" in c and "value" in c]
            if cookies:
                return cookies
    except (json.JSONDecodeError, TypeError):
        pass
    cookies = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or (line.startswith('#') and not line.startswith('#HttpOnly_')):
            continue
        if line.startswith('#HttpOnly_'):
            line = line[len('#HttpOnly_'):]
        parts = line.split('\t')
        if len(parts) >= 7:
            cookie = {"name": parts[5], "value": parts[6], "domain": parts[0],
                      "path": parts[2], "secure": parts[3].upper() == "TRUE"}
            # В Netscape cookies.txt ноль означает сеансовый cookie.
            if parts[4] and parts[4] != '0':
                cookie["expiry"] = parts[4]
            cookies.append(cookie)
    return cookies


def _safe_domain(domain):
    return re.sub(r'[^a-zA-Z0-9.]', '_', domain)


def _num(text):
    """Номер главы из поля ввода ("12", "7.5", "7,5") или None для пустого поля.
    ValueError — если введено не число."""
    text = str(text if text is not None else "").strip().replace(",", ".")
    if not text:
        return None
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError(text)
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(text)
    return value


def chapter_filter_from(selection):
    """Выбор глав из окна скачивания -> (chapter_filter для загрузчика, текст ошибки).
    selection: {"mode": "all" | "one" | "range" | "pick", "one", "from", "to", "keys"}."""
    selection = selection or {}
    mode = selection.get("mode") or "all"
    try:
        if mode == "one":
            n = _num(selection.get("one"))
            if n is None:
                return None, "Укажите номер главы."
            return {"start": n, "end": n}, ""
        if mode == "range":
            start, end = _num(selection.get("from")), _num(selection.get("to"))
            if start is None and end is None:
                return None, "Укажите хотя бы одну границу диапазона глав."
            if start is not None and end is not None and start > end:
                start, end = end, start
            return {"start": start, "end": end}, ""
    except ValueError:
        return None, "Номер главы — это число, например 12 или 7.5."
    if mode == "pick":
        keys = [str(k) for k in (selection.get("keys") or [])]
        if not keys:
            return None, "Отметьте в списке хотя бы одну главу."
        return {"keys": keys}, ""
    if mode != "all":
        return None, "Выберите, какие главы скачать."
    return None, ""


def _available_path(folder, name, extension=""):
    """При повторной сборке оставляем старую книгу или папку с главами на месте."""
    path = folder / (name + extension)
    i = 2
    while os.path.lexists(path):
        path = folder / f"{name} ({i}){extension}"
        i += 1
    return path


class DownloadController(Bag):
    groupDomains = GROUP_DOMAINS
    sites = SITES

    authStatusChanged = pyqtSignal()
    authBusyChanged = pyqtSignal()
    authDialogChanged = pyqtSignal()
    runningChanged = pyqtSignal()
    queueItemsChanged = pyqtSignal()
    queuePausedChanged = pyqtSignal()
    currentJobChanged = pyqtSignal()
    stoppingChanged = pyqtSignal()
    percentChanged = pyqtSignal()
    statusTextChanged = pyqtSignal()
    chapterTextChanged = pyqtSignal()
    finishedOk = pyqtSignal(str, str)
    failed = pyqtSignal(str)
    warned = pyqtSignal(str)
    searchResultsChanged = pyqtSignal()
    searchBusyChanged = pyqtSignal()
    searchNoteChanged = pyqtSignal()
    chapterListChanged = pyqtSignal()
    chapterListBusyChanged = pyqtSignal()
    chapterListNoteChanged = pyqtSignal()
    exportProgress = pyqtSignal(int, int)   # из потока сборки EPUB/PDF

    authStatus = P("QVariantMap", "authStatus", authStatusChanged, {})
    authBusy = P(bool, "authBusy", authBusyChanged, False)
    authDialog = P("QVariantMap", "authDialog", authDialogChanged, {})
    running = P(bool, "running", runningChanged, False)
    queueItems = P("QVariantList", "queueItems", queueItemsChanged, [])
    queuePaused = P(bool, "queuePaused", queuePausedChanged, False)
    currentJob = P("QVariantMap", "currentJob", currentJobChanged, {})
    stopping = P(bool, "stopping", stoppingChanged, False)
    percent = P(int, "percent", percentChanged, 0)
    statusText = P(str, "statusText", statusTextChanged, "")
    chapterText = P(str, "chapterText", chapterTextChanged, "")
    searchResults = P("QVariantList", "searchResults", searchResultsChanged, [])
    searchBusy = P(bool, "searchBusy", searchBusyChanged, False)
    searchNote = P(str, "searchNote", searchNoteChanged, "")
    # Главы для выбора: [{"key", "label", "number"}]; chapterListUrl — для какой ссылки загружены.
    chapterList = P("QVariantList", "chapterList", chapterListChanged, [])
    chapterListBusy = P(bool, "chapterListBusy", chapterListBusyChanged, False)
    chapterListNote = P(str, "chapterListNote", chapterListNoteChanged, "")
    chapterListUrl = P(str, "chapterListUrl", chapterListChanged, "")

    def __init__(self, backend):
        super().__init__(backend)
        self._backend = backend
        self._loader = None
        self._auth_loader = None
        self._auth_thread = None
        self._auth_timer = None
        self._auth_after = None
        self._comx_verified = False
        self._rejected_token = None
        self._edge_sites = set()
        self._v.update(authStatus={}, authBusy=False, authDialog={"visible": False, "site": "", "message": ""},
                       running=False, percent=0, statusText="", chapterText="",
                       searchResults=[], searchBusy=False, searchNote="",
                       chapterList=[], chapterListBusy=False, chapterListNote="", chapterListUrl="")
        self._search_gen = 0
        self._chapters_gen = 0
        self._search_pending = {}
        self._search_failed = []
        self._export_format = None
        self._export_dir = None
        self._export_task = None
        self._chapter_loader = None
        self._download_result = None
        self._download_error = ""
        self._warned_run = False
        self.exportProgress.connect(self._on_export_progress)
        # Очередь принадлежит только этому запуску. В ней нет загрузчиков и сеансов.
        self._queue = []
        self._current_job = None
        self._next_id = 0
        self._series_names = {}
        self._shutting_down = False
        self._queue_timer = QTimer(self)
        self._queue_timer.setSingleShot(True)
        self._queue_timer.timeout.connect(self._advance_queue)
        self.authBusyChanged.connect(self._schedule_queue)
        self.authDialogChanged.connect(self._schedule_queue)

    @pyqtSlot(result="QVariantList")
    def siteList(self):
        return SITES

    @pyqtSlot(str, result="QVariantList")
    def siteLinks(self, site):
        return [{"label": label, "url": url} for label, url in SITE_LINKS.get(site, [])]

    @pyqtSlot(result=bool)
    def hasComxWebView(self):
        return comx_webview.available()

    @pyqtSlot(str, result=str)
    def groupDomain(self, domain):
        return group_login_domain(domain)

    @pyqtSlot(result="QVariantList")
    def domainList(self):
        return list(GROUP_DOMAINS)

    # -- буфер обмена
    @pyqtSlot(result=str)
    def clipboardLink(self):
        """Ссылка из буфера обмена, если это страница поддерживаемого сайта, иначе пустая строка."""
        text = (QApplication.clipboard().text() or "").strip()
        if not text.startswith(("http://", "https://")) or any(c.isspace() for c in text):
            return ""
        if is_comx_url(text):
            return self.comxBookLink(text)
        return text if self.detect(text)["site"] else ""

    @pyqtSlot(str, result=str)
    def comxBookLink(self, text):
        """Передаём в обычный браузер только публичную карточку, без параметров входа."""
        text = text.strip()
        if not is_comx_url(text):
            return ""
        path = urlparse(text).path
        if not re.fullmatch(r"/[0-9]+-[\w.%-]+\.html", path, re.I):
            return ""
        return "https://com-x.life" + path

    @pyqtSlot()
    def importComxBook(self):
        """Добавить книгу, которую пользователь скачал в авторизованном браузере."""
        from app.book_import import import_download

        if self.running or self.authBusy:
            return
        root = self._backend.config.get("root_dir")
        if not root or not os.path.isdir(root):
            self._backend.toast("warn", "Сначала выберите папку библиотеки в настройках.")
            return
        downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        path, _ = QFileDialog.getOpenFileName(None, "Выберите главу с Com-X", downloads, "Книги (*.cbz *.pdf)")
        if not path:
            return
        self.set("percent", 0)
        self.set("statusText", "Проверка и добавление книги…")
        self.set("chapterText", Path(path).name)
        self.set("running", True)

        def done(book, error):
            self._export_task = None
            self._finish_run()
            if error is None:
                self.finishedOk.emit(Path(book).stem, str(book))
            elif not isinstance(error, InterruptedError):
                self.failed.emit(f"Не удалось добавить книгу. {error}")

        self._export_task = run_async(lambda: import_download(path, root, lambda: self.stopping), done, self)

    # -- определение сайта по ссылке
    @pyqtSlot(str, result="QVariantMap")
    def detect(self, url):
        url = url.strip()
        unknown = {"site": "", "domain": ""}
        try:
            parsed = urlparse(url)
            if (parsed.scheme not in ("http", "https") or parsed.username is not None
                    or parsed.port is not None or "\\" in url or any(c.isspace() for c in url)):
                return unknown
            domain = parsed.hostname or ""
        except ValueError:
            # Сигнал приходит и во время набора ещё неполного URL.
            return unknown

        def matches(host):
            return domain == host or domain.endswith("." + host)

        site = ""
        if domain:
            if any(matches(d) for d in MANGALIB_DOMAINS):
                site = "MangaLib"
            elif is_comx_url(url):
                site = "Com-X.life"
            elif domain in HUB_HOSTS:
                site = "MangaHub.ru"
            elif matches("mangabuff.ru"):
                site = "MangaBuff"
            elif is_group_domain(domain):
                site = "ReadManga/MintManga"
        return {"site": site, "domain": domain} if site else unknown

    def _valid_link(self, site, url):
        detected = self.detect(url)["site"]
        if detected == "Com-X.life" and not self.comxBookLink(url):
            self._backend.toast("warn", "Нужна ссылка на серию Com-X. Ссылку из письма открывайте только в браузере.")
            return False
        if not detected:
            self._backend.toast("warn", "Вставьте ссылку на мангу с одного из поддерживаемых сайтов.")
            return False
        if site != detected:
            self._backend.toast("warn", f"Ссылка ведёт на {detected}. Выберите этот сайт или измените ссылку.")
            return False
        return True

    # -- поиск по сайтам
    @pyqtSlot(str)
    def search(self, query):
        """Ищет на всех сайтах параллельно; результаты добавляются по мере ответов."""
        query = (query or "").strip()
        if len(query) < 2:
            self._backend.toast("warn", "Введите хотя бы два символа для поиска.")
            return
        self._search_gen += 1
        gen = self._search_gen
        self._search_pending = {site: label for site, (label, _fn) in site_search.SEARCHERS.items()}
        self._search_failed = []
        self.set("searchResults", [])
        self.set("searchBusy", True)
        self._update_search_note()
        for site, (label, fn) in site_search.SEARCHERS.items():
            options = {"edge_only": True} if site == "Com-X.life" and site in self._edge_sites else {}
            run_async(lambda fn=fn, options=options: fn(query, **options),
                      lambda res, err, site=site, label=label: self._on_search_part(gen, site, label, res, err), self)

    @pyqtSlot()
    def clearSearch(self):
        self._search_gen += 1
        self._search_pending = {}
        self.set("searchResults", [])
        self.set("searchBusy", False)
        self.set("searchNote", "")

    def _on_search_part(self, gen, site, label, results, error):
        if gen != self._search_gen:
            return  # ответ на устаревший запрос
        self._search_pending.pop(site, None)
        if error is not None:
            logging.warning("Поиск на %s не удался: %s", label, type(error).__name__)
            code = re.search(r"\bHTTP (\d{3})\b", str(error))
            if isinstance(error, requests.Timeout):
                reason = "нет ответа"
            elif isinstance(error, requests.HTTPError) and error.response is not None:
                reason = f"HTTP {error.response.status_code}"
            else:
                reason = code.group() if code else "проверка в браузере" if "Anubis" in str(error) else ""
            self._search_failed.append(f"{label} ({reason})" if reason else label)
        elif results:
            items = list(self.get("searchResults", []))
            items.extend(dict(r, site=site, siteLabel=label, cover=qml_image_url(r.get("cover") or ""))
                         for r in results)
            self.set("searchResults", items)
        if not self._search_pending:
            self.set("searchBusy", False)
        self._update_search_note()

    def _update_search_note(self):
        found = len(self.get("searchResults", []))
        parts = [f"Найдено: {found}" if found else ("Ничего не найдено" if not self._search_pending else "")]
        if self._search_pending:
            parts.append("ищу на " + ", ".join(self._search_pending.values()) + "…")
        if self._search_failed:
            parts.append("недоступны: " + ", ".join(self._search_failed))
        self.set("searchNote", " · ".join(p for p in parts if p))

    # -- статус авторизации
    @pyqtSlot(str, str)
    def checkAuth(self, site, domain):
        ok = lambda text, btn: {"kind": "ok", "text": text, "button": btn}
        if "MangaLib" in site:
            token = ""
            path = DATA / 'mangalib_token.json'
            if path.exists():
                try:
                    token = json.loads(path.read_text(encoding='utf-8')).get("token", "")
                except Exception as e:
                    logging.error(f"Не удалось прочитать токен MangaLib: {e}")
            if token and token == self._rejected_token:
                st = {"kind": "warn", "text": "Сайт отклонил токен (HTTP 401). Войдите заново.", "button": "Обновить токен"}
            elif token:
                st = {"kind": "info", "text": "Токен сохранён. Для закрытых глав может потребоваться повторный вход.",
                      "button": "Обновить токен"}
            else:
                st = {"kind": "warn", "text": "Токена нет. Для 18+ войдите в аккаунт.", "button": "Войти в аккаунт"}
        elif "Com-X" in site and self.hasComxWebView():
            if self._comx_verified:
                st = ok("Вход в Com-X подтверждён в профиле читалки.", "Проверить вход")
            elif comx_webview.profile_dir().is_dir():
                st = {"kind": "info", "text": "При скачивании Com-X проверит вход в профиле читалки.",
                      "button": "Проверить вход"}
            else:
                st = {"kind": "info", "text": "Для Com-X войдите в открывшемся окне Edge. Оно закроется после входа.",
                      "button": "Войти в Com-X"}
        elif "Com-X" in site:
            logged_in = False
            try:
                cookies = json.loads((DATA / 'comx_cookies.json').read_text(encoding='utf-8'))
                logged_in = ComXDownloadThread._has_login(cookies)
            except Exception:
                pass
            st = ok("Сеанс Com-X сохранён в читалке.", "Обновить вход") if logged_in else \
                {"kind": "error", "text": "Нет сохранённого входа для автоматического скачивания.", "button": "Войти в аккаунт"}
        elif "MangaHub" in site:
            host = hub_auth_host(domain)
            st = ok(f"Сеанс для {host} сохранён.", "Обновить вход") if hub_cookie_path(host).is_file() else \
                {"kind": "info", "text": f"Для {host} может потребоваться проверка в браузере.", "button": "Войти в аккаунт"}
        elif "MangaBuff" in site:
            st = ok("Вход выполнен.", "Обновить вход") if (DATA / 'mangabuff_cookies.json').exists() else \
                {"kind": "info", "text": "Вход не обязателен — нужен только для закрытых и 18+ глав.",
                 "button": "Войти в аккаунт"}
        else:
            domain = group_login_domain((domain or "").strip())
            if not domain:
                st = {"kind": "info", "text": "Выберите сайт или вставьте ссылку на мангу.", "button": "Войти в аккаунт"}
            else:
                path = DATA / f'group_cookies_{_safe_domain(domain)}.json'
                try:
                    saved = group_cookies(json.loads(path.read_text(encoding="utf-8")), domain, imported=True)
                except (OSError, ValueError):
                    saved = []
                if domain == MINT_HOST:
                    saved = [c for c in saved if c["name"] in MINT_LOGIN_COOKIES and c["value"]]
                if saved:
                    st = ok(f"Сеанс для {domain} сохранён.", "Обновить вход")
                elif domain == MINT_HOST:
                    st = {"kind": "info", "text": "Для чтения MintManga войдите через GroupLe.",
                          "button": "Войти в аккаунт"}
                else:
                    st = {"kind": "info", "text": f"Открытые главы на {domain} доступны без входа.",
                          "button": "Войти в аккаунт"}
        self.set("authStatus", st)

    # -- вход в аккаунт
    @pyqtSlot(str, str)
    @pyqtSlot(str, str, bool)
    def startAuth(self, site, domain, edge_only=False):
        if self.running or self.authBusy or site not in SITES:
            return
        if "MangaLib" in site:
            self._auth_mangalib(edge_only=edge_only, preferred=domain)
            return
        if "ReadManga" in site:
            domain = group_login_domain((domain or "").strip())
            if not is_group_domain(domain):
                self._backend.toast("warn", "Выберите сайт или вставьте ссылку на мангу, затем нажмите «Войти в аккаунт».")
                return
            loader, label = GroupDownloadThread(f"https://{domain}/", ""), domain
        elif "Com-X" in site:
            loader, label = ComXDownloadThread("https://com-x.life", ""), "com-x.life"
            loader.use_webview = self.hasComxWebView()
        elif "MangaBuff" in site:
            loader, label = MangaBuffDownloadThread("https://mangabuff.ru/", ""), "mangabuff.ru"
        else:
            label = hub_auth_host(domain)
            loader = MangaHubDownloadThread(f"https://{label}/", "")
        if edge_only:
            self._edge_sites.add(site)
        else:
            self._edge_sites.discard(site)
        loader.edge_only = edge_only
        self.set("authBusy", True)
        self._run_auth(loader, label, lambda: (self.set("authBusy", False), self.checkAuth(site, domain)))

    def _run_auth(self, loader, label, after):
        automatic = isinstance(loader, ComXDownloadThread) and loader.use_webview
        if automatic:
            self._comx_verified = False
        self._auth_loader = loader
        self._auth_after = after
        loader.status.connect(self._on_auth_status)
        self.set("authDialog", {"visible": True, "site": label, "automatic": automatic,
                                "message": f"Открываю браузер для входа на {label}…"})
        self._auth_thread = threading.Thread(target=loader.auth_via_browser, daemon=True)
        self._auth_thread.start()
        self._auth_timer = QTimer(self)
        self._auth_timer.timeout.connect(self._poll_auth)
        self._auth_timer.start(300)

    def _on_auth_status(self, text):
        d = dict(self.get("authDialog", {}))
        d["message"] = text
        self.set("authDialog", d)

    def _poll_auth(self):
        if self._auth_thread and self._auth_thread.is_alive():
            return
        self._auth_timer.stop()
        self._auth_timer.deleteLater()
        self._auth_loader.status.disconnect(self._on_auth_status)
        auth_error = getattr(self._auth_loader, "auth_error", "")
        if isinstance(self._auth_loader, ComXDownloadThread) and self._auth_loader.use_webview:
            self._comx_verified = self._auth_loader._cookies_loaded
        self._auth_loader = None
        self.set("authDialog", {"visible": False, "site": "", "message": ""})
        after, self._auth_after = self._auth_after, None
        if after:
            after()
            if auth_error:
                self._backend.toast("error", auth_error)

    @pyqtSlot()
    def confirmAuth(self):
        if self._auth_loader:
            self._auth_loader.confirm_manual_auth()

    @pyqtSlot()
    def cancelAuth(self):
        if self._auth_loader:
            self._auth_loader.request_cancel()
        if self._loader is not None and self._loader.isRunning():
            # Вход всплыл посреди скачивания — без него скачивание не продолжить.
            self.cancel()

    def _auth_mangalib(self, edge_only=False, preferred=""):
        self.set("authBusy", True)
        result = {"token": None}

        def worker():
            from browser_driver import launch_authenticated_browser
            token, driver = None, None
            try:
                driver, name = launch_authenticated_browser(edge_only=edge_only)
                logging.info(f"Авторизация MangaLib через {name}")
                driver.set_page_load_timeout(45)
                _open_mangalib(driver, preferred)
                token = _wait_for_mangalib_login(driver)
            except MangaLibLoginError as exc:
                result["error"] = str(exc)
            except Exception as exc:
                logging.warning("MangaLib: ошибка входа в браузере (%s)", type(exc).__name__)
                if driver:
                    result["error"] = "Браузер не смог открыть MangaLib. Проверьте соединение."
                elif edge_only:
                    result["error"] = "Не удалось запустить Microsoft Edge для входа в MangaLib."
                else:
                    result["error"] = "Не удалось запустить Chrome или Edge для входа в MangaLib."
            finally:
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
            if token:
                status = MangaLibDownloadThread("https://mangalib.me/", "", token=token).session_status()
                if status == 401:
                    result["rejected"] = True
                    return
                result["token"] = token

        self._backend.toast("info", "Войдите в MangaLib в открывшемся браузере. Токен сохранится автоматически.")
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        timer = QTimer(self)

        def poll():
            if thread.is_alive():
                return
            timer.stop()
            timer.deleteLater()
            self.set("authBusy", False)
            if result["token"]:
                DATA.mkdir(parents=True, exist_ok=True)
                (DATA / 'mangalib_token.json').write_text(json.dumps({"token": result["token"]}), encoding='utf-8')
                self._rejected_token = None
                self._backend.toast("success", "Токен сохранён.")
            elif result.get("rejected"):
                self._backend.toast("error", "MangaLib отклонил новый токен (HTTP 401). Прежний токен оставлен без изменений.")
            else:
                self._backend.toast("error", result.get("error") or "MangaLib не завершил вход. Повторите попытку.")
            self.checkAuth("MangaLib", "")

        timer.timeout.connect(poll)
        timer.start(500)

    @pyqtSlot(str)
    def importCookies(self, domain):
        domain = group_login_domain((domain or "").strip())
        if not is_group_domain(domain):
            self._backend.toast("warn", "Сначала выберите сайт или вставьте ссылку на мангу.")
            return
        path, _ = QFileDialog.getOpenFileName(None, "Выберите файл с куки", "", "Куки (*.json *.txt);;Все файлы (*.*)")
        if not path:
            return
        try:
            raw = Path(path).read_text(encoding='utf-8')
        except Exception as e:
            self._backend.toast("error", f"Не удалось прочитать файл: {e}")
            return
        site = GroupDownloadThread(f"https://{domain}/", "")
        cookies = site._site_cookies(parse_cookie_file(raw), imported=True)
        if not cookies:
            self._backend.toast("error", f"В файле нет куки для {domain}. Выберите JSON или cookies.txt этого сайта.")
            return
        DATA.mkdir(parents=True, exist_ok=True)
        (DATA / f'group_cookies_{_safe_domain(domain)}.json').write_text(json.dumps(cookies), encoding='utf-8')
        self._backend.toast("success", f"Куки для {domain} импортированы: {len(cookies)}.")
        self.checkAuth("ReadManga/MintManga", domain)

    # -- выбор глав
    @pyqtSlot(str, str)
    def loadChapters(self, site, url):
        """Загружает список глав манги для окна выбора (в фоне)."""
        url = (url or "").strip()
        if not self._valid_link(site, url):
            return
        self.clearChapters()
        gen = self._chapters_gen
        try:
            loader = self._make_loader(site, url, "", "Папки с картинками", None)
        except (ValueError, OSError) as exc:
            self._on_chapters(gen, None, exc)
            return
        self._chapter_loader = loader
        self._v["chapterListUrl"] = url
        self.chapterListChanged.emit()
        self.set("chapterListBusy", True)
        note = "Загружаю список глав…"
        if "Com-X" in site:
            note = "Загружаю список глав через браузер без окна — это займёт несколько секунд…"
        self.set("chapterListNote", note)
        run_async(loader.list_chapters, lambda res, err: self._on_chapters(gen, res, err), self)

    def _on_chapters(self, gen, chapters, error):
        if gen != self._chapters_gen:
            return  # ответ для другой ссылки
        self._remember_rejected_token(self._chapter_loader)
        self._chapter_loader = None
        self.set("chapterListBusy", False)
        if error is not None:
            self.set("chapterList", [])
            self.set("chapterListNote", f"Не удалось получить главы: {error}")
            return
        chapters = [{"key": str(c["key"]), "label": str(c["label"]), "number": str(c.get("number", ""))}
                    for c in (chapters or [])]
        self.set("chapterList", chapters)
        self.set("chapterListNote", f"Глав: {len(chapters)}" if chapters else "На странице манги нет глав.")

    @pyqtSlot()
    def clearChapters(self):
        self._chapters_gen += 1
        if self._chapter_loader is not None:
            self._chapter_loader.request_cancel()
            self._chapter_loader = None
        self._v["chapterListUrl"] = ""
        self.set("chapterList", [])
        self.chapterListChanged.emit()
        self.set("chapterListBusy", False)
        self.set("chapterListNote", "")

    # -- скачивание
    def _make_loader(self, site, url, root, output_format, chapter_filter):
        if "MangaLib" in site:
            token = ""
            path = DATA / 'mangalib_token.json'
            if path.exists():
                try:
                    token = json.loads(path.read_text(encoding='utf-8')).get("token", "")
                except Exception as e:
                    logging.error(f"Не удалось прочитать токен MangaLib: {e}")
            return MangaLibDownloadThread(url, root, token=token, output_format=output_format,
                                          chapter_filter=chapter_filter)
        if site == "Com-X.life":
            url = self.comxBookLink(url) or url
        if "ReadManga" in site:
            page = urlparse(url)
            host = group_login_domain(page.hostname)
            if host and host != page.hostname:
                # Переносим только путь манги. У каждого домена свой сеанс.
                url = page._replace(scheme="https", netloc=host, query="", fragment="", params="").geturl()
        loader_class = {
            "ReadManga/MintManga": GroupDownloadThread, "MangaHub.ru": MangaHubDownloadThread,
            "MangaBuff": MangaBuffDownloadThread, "Com-X.life": ComXDownloadThread,
        }[site]
        loader = loader_class(url, root, output_format=output_format, chapter_filter=chapter_filter)
        if site == "Com-X.life":
            loader.use_webview = self.hasComxWebView()
        loader.edge_only = site in self._edge_sites
        return loader

    # -- последовательная очередь
    @staticmethod
    def _job_view(job):
        chapters = job["chapters"]
        if not chapters:
            label = "все главы"
        elif "keys" in chapters:
            label = job.get("picked_label") or f"выбрано глав: {len(chapters['keys'])}"
        else:
            a, b = chapters["start"], chapters["end"]
            if a == b:
                label = f"глава {a:g}"
            elif a is None:
                label = f"до главы {b:g}"
            elif b is None:
                label = f"с главы {a:g}"
            else:
                label = f"главы {a:g}–{b:g}"
        link = urlparse(job["url"])
        return {"id": job["id"], "name": job.get("title") or link.hostname + unquote(link.path),
                "details": f"{link.hostname} · {job['format']} · {label}",
                "error": job.get("error", "")}

    def _publish_queue(self):
        self.set("queueItems", [self._job_view(job) for job in self._queue])

    def _schedule_queue(self):
        if not self._shutting_down and self._queue and not self.running and not self.queuePaused:
            self._queue_timer.start(0)

    @pyqtSlot(bool)
    def setQueuePaused(self, paused):
        """При паузе текущая задача, включая сборку книги, завершается штатно."""
        self.set("queuePaused", paused)
        if not paused:
            self._schedule_queue()

    @pyqtSlot(int)
    def removeQueued(self, job_id):
        self._queue = [job for job in self._queue if job["id"] != job_id]
        self._publish_queue()

    @pyqtSlot()
    def clearQueue(self):
        self._queue.clear()
        self._publish_queue()

    @pyqtSlot(int)
    def retryQueued(self, job_id):
        for job in self._queue:
            if job["id"] == job_id and job.get("error"):
                self._queue.remove(job)
                job.pop("error")
                self._queue.append(job)
                self._publish_queue()
                self._schedule_queue()
                return

    def _series_name(self, source, root, name):
        # Один URL докачивает свой том. Два одноимённых тайтла из разных
        # источников в одной сессии не должны попасть в одну папку или CBZ.
        extension = ".cbz" if name.endswith(".cbz") else ""
        stem = name.removesuffix(extension) if extension else name
        candidate = stem
        index = 1
        while True:
            key = os.path.normcase(os.path.abspath(root / candidate))
            owner = self._series_names.get(key)
            # Без истории источников оставляем стандартную докачку в библиотеку.
            # Суффикс же не должен занимать чужое, уже существующее имя.
            if (owner == source or (owner is None and index == 1)
                    or not (os.path.lexists(root / candidate) or os.path.lexists(root / (candidate + ".cbz")))):
                self._series_names[key] = source
                return candidate + extension
            index += 1
            candidate = f"{stem} ({index})"

    @pyqtSlot(str, str, str, "QVariantMap", result=bool)
    def start(self, site, url, output_format, selection):
        if self._shutting_down or self.stopping or self.authBusy:
            return False
        url = (url or "").strip()
        root = self._backend.config.get("root_dir")
        if not self._valid_link(site, url):
            return False
        if output_format not in ("CBZ (архив)", "Папки с картинками", *EXPORT_FORMATS):
            self._backend.toast("warn", "Выберите формат сохранения.")
            return False
        if not root or not os.path.isdir(root):
            self._backend.toast("warn", "Сначала выберите папку с мангой в настройках.")
            return False
        chapter_filter, problem = chapter_filter_from(selection)
        if problem:
            self._backend.toast("warn", problem)
            return False
        if chapter_filter and "keys" in chapter_filter:
            available = {c["key"] for c in self.chapterList}
            if self.chapterListUrl != url or not available.issuperset(chapter_filter["keys"]):
                self._backend.toast("warn", "Список глав изменился. Загрузите его заново.")
                return False
        job = {"site": site, "url": self.comxBookLink(url) if site == "Com-X.life" else url,
               "format": output_format, "chapters": chapter_filter, "root": os.path.abspath(root)}
        for other in [self._current_job, *self._queue]:
            if other and all(other[key] == value for key, value in job.items()):
                if other.get("error"):
                    self.retryQueued(other["id"])
                    return True
                self._backend.toast("info", "Эта загрузка уже в очереди.")
                return False
        self._next_id += 1
        job["id"] = self._next_id
        job["title"] = next((r.get("title") for r in self.searchResults if r.get("url") == url), "")
        if chapter_filter and len(chapter_filter.get("keys", [])) == 1:
            selected = chapter_filter["keys"][0]
            job["picked_label"] = next((c.get("label") for c in self.chapterList if c["key"] == selected), "")
        self._queue.append(job)
        self._publish_queue()
        self._advance_queue()
        return True

    def _advance_queue(self):
        if (self._shutting_down or self.running or self._current_job or self.queuePaused
                or self.authBusy or self._auth_loader is not None):
            return
        job = next((item for item in self._queue if not item.get("error")), None)
        if job is None:
            return
        self._queue.remove(job)
        self._current_job = job
        self.set("currentJob", self._job_view(job))
        self._publish_queue()
        site, url = job["site"], job["url"]
        root, output_format = job["root"], job["format"]
        # Книгу собираем только из текущего выбора. Папка серии может уже
        # содержать другие главы, архивы и пользовательские файлы.
        self._export_format = output_format if output_format in EXPORT_FORMATS else None
        self._warned_run = False
        self._download_result = None
        self._download_error = ""
        try:
            if not os.path.isdir(root):
                raise ValueError("Папка библиотеки больше недоступна.")
            if self._export_format:
                root = tempfile.mkdtemp(prefix=".kirsh-", dir=root)
                self._export_dir = Path(root)
                output_format = "Папки с картинками"
            loader = self._make_loader(site, url, root, output_format, job["chapters"])
            if not self._export_format:
                page = urlparse(url)
                source = (site, page.hostname, unquote(page.path).rstrip("/"))
                loader.output_name_resolver = lambda folder, name: self._series_name(source, folder, name)
        except Exception as exc:
            self._recover_chapters()
            self._finish_run(str(exc) or "Не удалось создать загрузчик.")
            return
        if "ReadManga" in site or "MangaHub" in site:
            loader.need_auth.connect(lambda: self._on_need_auth(loader, loader.domain))
        elif "MangaBuff" in site:
            loader.need_auth.connect(lambda: self._on_need_auth(loader, "mangabuff.ru"))
        elif "Com-X" in site:
            loader.need_auth.connect(lambda: self._on_need_auth(loader, "com-x.life"))
        self._loader = loader
        self.set("percent", 0)
        self.set("statusText", "Подготовка…")
        self.set("chapterText", "")
        self.set("running", True)
        loader.progress.connect(self._on_progress)
        loader.status.connect(self._on_status)
        loader.downloaded.connect(self._on_downloaded)
        loader.error.connect(self._on_download_error)
        loader.finished.connect(self._on_loader_stopped)
        loader.warning.connect(self._on_warning)
        loader.start()

    def _on_warning(self, msg):
        self._warned_run = True
        self.warned.emit(msg)

    def _on_need_auth(self, loader, label):
        if loader is self._loader and not self.stopping:
            self._run_auth(loader, label, None)

    def _on_status(self, text):
        if not self.stopping:
            self.set("statusText", text)

    def _on_progress(self, current, total, name):
        self.set("percent", int(current / total * 100) if total > 0 else 0)
        self.set("chapterText", f"Глава {current} из {total}: {name}")

    def _on_downloaded(self, title, folder):
        self._download_result = (title, folder)

    def _on_download_error(self, message):
        self._download_error = message

    def _remember_rejected_token(self, loader):
        if isinstance(loader, MangaLibDownloadThread) and loader.session_rejected:
            self._rejected_token = loader.token
            self.checkAuth("MangaLib", "")

    def _recover_chapters(self):
        """После сбоя или отмены оставляем готовые страницы в видимой папке библиотеки."""
        stage, self._export_dir = self._export_dir, None
        if stage is None or not stage.exists():
            return
        try:
            if not any(path.is_file() for path in stage.rglob("*")):
                shutil.rmtree(stage)
                return
            children = list(stage.iterdir())
            source = children[0] if len(children) == 1 and children[0].is_dir() else stage
            name = source.name if source != stage else "Скачанные главы"
            saved = _available_path(stage.parent, name)
            source.rename(saved)
            if source != stage:
                stage.rmdir()
        except OSError as exc:
            logging.warning("Не удалось перенести главы из %s: %s", stage, exc)
            saved = stage
        self.warned.emit(f"Скачанные страницы сохранены в папке {saved}")

    def _finish_run(self, error=""):
        job, self._current_job = self._current_job, None
        if error and job is not None and not self._shutting_down:
            job["error"] = error
            self._queue.append(job)
            self._publish_queue()
        self.set("currentJob", {})
        self.set("stopping", False)
        self.set("running", False)
        if error:
            self.failed.emit(error)
        self._schedule_queue()

    def _on_loader_stopped(self):
        # finished() приходит и при отмене. До этого момента поток может ещё
        # писать на диск, закрывать браузер или освобождать временные файлы.
        self._remember_rejected_token(self._loader)
        self._loader = None
        if self.stopping or not self._download_result:
            self._recover_chapters()
            error = "" if self.stopping else self._download_error or "Загрузчик завершился без результата."
            self._finish_run(error)
            return
        title, folder = self._download_result
        fmt = self._export_format
        if not fmt:
            self._finish_run()
            self.finishedOk.emit(title, folder)
            return
        stage = self._export_dir
        source = Path(folder)
        if not source.is_dir() or source.resolve().parent != stage.resolve():
            self._recover_chapters()
            self._finish_run("Загрузчик не вернул папку с главами для сборки книги.")
            return
        extension = "." + fmt.lower()
        self.set("percent", 0)
        self.set("statusText", f"Сборка {fmt}…")
        self.set("chapterText", "")

        def job():
            book = stage / ("book" + extension)
            book_export.export_book(folder, str(book), title, fmt,
                                    progress=self.exportProgress.emit, should_stop=lambda: self.stopping)
            out_path = _available_path(stage.parent, source.name, extension)
            book.rename(out_path)
            if not self._warned_run:
                shutil.rmtree(stage, ignore_errors=True)
            return str(out_path)

        def done(out_path, error):
            self._export_task = None
            if error or self._warned_run:
                self._recover_chapters()
            else:
                self._export_dir = None
            if error is not None:
                cancelled = self.stopping or isinstance(error, book_export.ExportCancelled)
                self._finish_run("" if cancelled else f"Не удалось собрать {fmt}: {error}")
                return
            self._finish_run()
            self.finishedOk.emit(title, out_path)

        self._export_task = run_async(job, done, self)

    def _on_export_progress(self, done, total):
        self.set("percent", int(done / total * 100) if total > 0 else 0)
        self.set("chapterText", f"Страница {done} из {total}")

    @pyqtSlot()
    def cancel(self):
        if not self.running or self.stopping:
            return
        self.set("stopping", True)
        self.set("statusText", "Останавливаю скачивание…")
        if self._loader is not None:
            self._loader.request_cancel()

    def shutdown(self):
        """Вызывается после закрытия окна, когда обработчики finished уже не сработают."""
        self._shutting_down = True
        self._queue_timer.stop()
        self.clearQueue()
        self.cancel()
        if self._auth_loader is not None:
            self._auth_loader.request_cancel()
        if self._chapter_loader is not None:
            self._chapter_loader.request_cancel()
        if self._loader is not None:
            self._loader.wait()
        if self._export_task is not None:
            self._export_task.wait()
        self._recover_chapters()
