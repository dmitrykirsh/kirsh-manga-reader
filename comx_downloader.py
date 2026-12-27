import os
import re
import json
import logging
import time
import tempfile
import zipfile
from pathlib import Path
from threading import Event
from urllib.parse import urljoin, urlparse

from download_base import BaseDownloadThread, DownloadCancelled
import comx_webview

COMX_HOSTS = ("com-x.life", "www.com-x.life")
LOGIN_COOKIES = {"dle_user_id", "dle_password", "PHPSESSID"}


def is_comx_url(url):
    try:
        parsed = urlparse(url)
        return (parsed.scheme == 'https' and parsed.hostname in COMX_HOSTS
                and parsed.username is None and parsed.port in (None, 443) and '\\' not in url)
    except ValueError:
        return False


class ComXPageError(RuntimeError):
    """Браузер получил страницу ошибки вместо запрошенного документа."""


class ComXLoginRequired(ComXPageError):
    """Сайт запросил повторный вход в профиль читалки."""


def check_comx_response(driver, *, wait=None):
    """Проверяем ответ без перезагрузки. У промежуточного /_c бывает HTTP 404."""
    for step in range(21):
        url = driver.current_url
        if not is_comx_url(url):
            raise ComXPageError("Браузер перешёл на другой сайт при открытии Com-X.")
        match = re.fullmatch(r"([45]\d\d)\s+(?:Forbidden|Unauthorized|Not Found|Too Many Requests|"
                             r"Bad Gateway|Service Unavailable|Gateway Timeout)", str(driver.title).strip(), re.I)
        status = int(match[1]) if match else driver.execute_script(
            "return performance.getEntriesByType('navigation')[0]?.responseStatus || 0")
        if urlparse(url).path.rstrip("/") != "/_c" or status not in (0, 200, 404):
            break
        # У сайта есть время на обычный переход. Не повторяем запрос и не
        # принимаем отсутствие перехода за отсутствие тайтла или неверный пароль.
        if step == 20:
            code = f" (HTTP {status})" if status else ""
            raise ComXPageError(f"Com-X не завершил проверку браузера{code}. "
                                "Можно скачать главу в обычном браузере и нажать «Добавить CBZ или PDF».")
        (wait or time.sleep)(0.25)
    if status == 401:
        raise ComXLoginRequired("Com-X не принял вход (HTTP 401). Войдите заново.")
    if status == 403:
        raise ComXPageError("Com-X запретил доступ к странице (HTTP 403). "
                            "Можно скачать главу в обычном браузере и нажать «Добавить CBZ или PDF».")
    if isinstance(status, int) and status >= 400:
        raise ComXPageError(f"Com-X не открыл страницу (HTTP {status}).")


def _quit(driver):
    if driver is not None:
        try:
            driver.quit()
        except Exception as e:
            logging.debug(f"Com-X: ошибка при закрытии браузера: {e}")


class ComXDownloadThread(BaseDownloadThread):
    def __init__(self, url, dest_root, output_format="Папки с картинками", chapter_filter=None):
        super().__init__(url, dest_root, output_format=output_format, chapter_filter=chapter_filter)
        self.manga_title = None
        self._cookies_loaded = False
        self._manual_confirm = False
        self._auth_done = Event()
        cookies_dir = Path(os.environ.get('LOCALAPPDATA', '')) / 'KirshMangaReader'
        self._cookies_file = cookies_dir / 'comx_cookies.json'
        self._saved_cookies = []
        self.auth_error = ""
        self.use_webview = False

    @staticmethod
    def _login_cookies(cookies):
        """Переносим только действующий вход Com-X, без служебных и сторонних cookies."""
        if not isinstance(cookies, list):
            return []
        selected = []
        now = time.time()
        for cookie in cookies:
            if not isinstance(cookie, dict) or not isinstance(cookie.get("name"), str):
                continue
            if cookie["name"] not in LOGIN_COOKIES:
                continue
            domain = str(cookie.get("domain") or "").removeprefix(".").lower()
            if domain not in COMX_HOSTS or not isinstance(cookie.get("value"), str) or not cookie["value"]:
                continue
            if cookie.get("expiry") is not None:
                try:
                    expiry = int(cookie["expiry"])
                except (ValueError, TypeError, OverflowError):
                    continue
                if expiry <= now:
                    continue
                cookie = dict(cookie, expiry=expiry)
            selected.append(cookie)
        if not any(c["name"] == "dle_user_id" and c["value"] != "0" for c in selected):
            return []
        return selected

    @classmethod
    def _has_login(cls, cookies):
        return bool(cls._login_cookies(cookies))

    def _load_cookies(self):
        """Сохранённые куки нужны только браузеру. Не отсылаем их на сторонние CDN."""
        self._saved_cookies = []
        if self._cookies_file.exists():
            try:
                cookies = json.loads(self._cookies_file.read_text(encoding="utf-8"))
                self._saved_cookies = self._login_cookies(cookies)
                return bool(self._saved_cookies)
            except Exception as e:
                logging.error(f"Не удалось загрузить куки Com-X: {e}")
        return False

    def confirm_manual_auth(self):
        self._manual_confirm = True

    def _save_login(self, cookies):
        self._cookies_file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._cookies_file.parent, delete=False) as tmp:
            path = Path(tmp.name)
        try:
            path.write_text(json.dumps(cookies), encoding="utf-8")
            os.replace(path, self._cookies_file)
        finally:
            path.unlink(missing_ok=True)
        self._saved_cookies = cookies
        self._cookies_loaded = True

    def auth_via_browser(self):
        from browser_driver import launch_authenticated_browser
        from selenium.common.exceptions import NoSuchWindowException

        driver = None
        self.auth_error = ""
        try:
            self.status.emit("Открываю браузер для авторизации...")
            if self.use_webview:
                self._cookies_loaded = False
                driver = comx_webview.ComXView(visible=True, check_cancelled=self.check_cancelled)
                self.status.emit("Войдите на com-x.life. После входа окно закроется автоматически.")
                driver.get("https://com-x.life/")
                for _ in range(600):
                    self.check_cancelled()
                    if driver.current_url and driver.signed_in():
                        self._cookies_loaded = True
                        self.status.emit("Вход в Com-X выполнен.")
                        return True
                    self._cancel_event.wait(0.5)
                self.auth_error = "Время ожидания входа в Com-X истекло."
                return False
            driver, _ = launch_authenticated_browser(edge_only=self.edge_only)
            driver.set_page_load_timeout(30)
            if self._cancel_requested:
                return False
            driver.get("https://com-x.life/")
            check_comx_response(driver, wait=self.wait_before_retry)
            self.status.emit("Войдите паролем или по почте. Откройте ссылку из письма в этом же окне браузера.")
            for _ in range(300):
                if self._cancel_requested:
                    self.status.emit("Авторизация отменена")
                    return False
                try:
                    url = driver.current_url
                    if is_comx_url(url) and urlparse(url).path.rstrip("/") != "/_c":
                        # Вкладки одного окна разделяют вход. Не читаем почту или саму ссылку.
                        cookies = self._login_cookies(driver.get_cookies())
                        if cookies and is_comx_url(driver.current_url) and not self._cancel_requested:
                            self._save_login(cookies)
                            self.status.emit("Сеанс Com-X сохранён.")
                            return True
                except NoSuchWindowException:
                    # После перехода по ссылке из письма пользователь мог
                    # закрыть исходную вкладку, оставив только новую.
                    if not self._switch_to_site(driver):
                        self.status.emit("Вкладка Com-X закрыта.")
                        return False
                    continue
                if self._manual_confirm:
                    self._manual_confirm = False
                    self._switch_to_site(driver)
                    self.status.emit("Проверяю вход. Ссылка из письма должна открыться в окне читалки.")
                self._cancel_event.wait(1)
            self.status.emit("Время ожидания входа истекло")
            return False
        except DownloadCancelled:
            self.status.emit("Авторизация отменена")
            return False
        except ComXPageError as exc:
            self.auth_error = str(exc)
            self.status.emit(self.auth_error)
            return False
        except Exception as e:
            logging.warning("Ошибка входа на Com-X: %s", type(e).__name__)
            if self.use_webview:
                self.auth_error = "Вход в Com-X не подтверждён. Проверьте окно Edge WebView2."
            self.status.emit("Вход на Com-X не выполнен. Проверьте окно браузера.")
            return False
        finally:
            _quit(driver)
            self._auth_done.set()

    @staticmethod
    def _switch_to_site(driver):
        from selenium.common.exceptions import NoSuchWindowException

        for handle in reversed(driver.window_handles):
            try:
                driver.switch_to.window(handle)
                if is_comx_url(driver.current_url):
                    return True
            except NoSuchWindowException:
                continue
        return False

    def _restore_login(self, driver):
        """Добавлять куки можно только в уже открытый документ своего сайта."""
        driver.get("https://com-x.life/")
        check_comx_response(driver, wait=self.wait_before_retry)
        for c in self._login_cookies(self._saved_cookies):
            if not is_comx_url(driver.current_url):
                raise ComXPageError("Браузер перешёл на другой сайт при входе на Com-X.")
            try:
                driver.add_cookie({k: v for k, v in c.items()
                                   if k in ('name', 'value', 'domain', 'path', 'expiry', 'secure', 'httpOnly')})
            except Exception as exc:
                logging.debug("Com-X: браузер не принял cookie (%s)", type(exc).__name__)

    def restore_saved_login(self, driver):
        """Поиск и список глав доступны гостям, но учитывают сохранённый вход."""
        if self._load_cookies():
            self._restore_login(driver)

    def _open_manga_page(self):
        """Восстанавливает вход на Com-X и получает список глав на странице манги."""
        from browser_driver import launch_authenticated_browser

        self.status.emit("Открываю браузер для доступа к сайту...")
        if self.use_webview:
            driver = comx_webview.ComXView(check_cancelled=self.check_cancelled)
        else:
            driver, _ = launch_authenticated_browser(edge_only=self.edge_only)
        try:
            driver.set_page_load_timeout(30)
            if not self.use_webview:
                self._restore_login(driver)
            self.status.emit("Получение списка глав...")
            return driver, self._read_manga_page(driver)
        except Exception:
            _quit(driver)
            raise

    def _read_manga_page(self, driver):
        self.check_cancelled()
        driver.get(self.url)
        check_comx_response(driver, wait=self.wait_before_retry)
        for _ in range(60):
            self.check_cancelled()
            if not is_comx_url(driver.current_url):
                raise RuntimeError("Страница манги должна находиться на сайте Com-X.")
            data = driver.execute_script("""
                const d = window.__DATA__;
                if (!d || !Array.isArray(d.chapters)) return null;
                return {title:d.title, news_id:d.news_id, chapters:d.chapters,
                    bulkdl:{blocked:d.bulkdl?.blocked, batch:d.bulkdl?.batch}};
            """)
            if data and isinstance(data.get('chapters'), list):
                return data
            if self.use_webview and not driver.signed_in() and driver.execute_script(
                    """return document.title.toLowerCase().includes("вход") &&
                              !!document.querySelector("input[type=email],input[type=password]")"""):
                raise ComXLoginRequired("Com-X запросил вход. Войдите в аккаунт в окне читалки.")
            self.wait_before_retry(0.5)
        raise RuntimeError("Com-X не отдал страницу манги. Проверьте ссылку или обновите вход в аккаунт.")

    @staticmethod
    def _chapter_number(ch):
        """Номер главы. Поле number в __DATA__ бывает неверным (у «# 2» и «# 3» встречалось 7),
        поэтому сначала берём номер из названия главы («# 12», «Глава 12»)."""
        m = re.search(r'(?:#|глава)\s*(\d+(?:[.,]\d+)?)', str(ch.get('title') or ''), re.IGNORECASE)
        if m:
            return m.group(1).replace(',', '.')
        return ch.get('number') if ch.get('number') not in (None, '') else ch.get('posi')

    @staticmethod
    def _chapters(data):
        chapters = data.get('chapters') or []
        return sorted(chapters, key=lambda x: int(x.get('posi') or 0))

    def list_chapters(self):
        """Если уже есть вход, запрашиваем тот же список, что при скачивании."""
        from browser_driver import launch_headless_browser

        if not is_comx_url(self.url):
            raise ValueError("Нужна ссылка на страницу манги на https://com-x.life/")
        driver = (comx_webview.ComXView(check_cancelled=self.check_cancelled) if self.use_webview
                  else launch_headless_browser(edge_only=self.edge_only))
        try:
            driver.set_page_load_timeout(30)
            if not self.use_webview:
                self.restore_saved_login(driver)
            data = self._read_manga_page(driver)
        finally:
            _quit(driver)
        result = []
        for ch in self._chapters(data):
            num = self._chapter_number(ch)
            title = (ch.get('title') or '').strip()
            label = f"Глава {num}" if num is not None else title
            if (num is not None and title
                    and not re.fullmatch(r'(?:#|глава)?\s*' + re.escape(str(num)), title.replace(',', '.'), re.IGNORECASE)):
                label += f" — {title}"
            result.append({"key": str(ch['id']), "label": label, "number": str(num) if num is not None else ""})
        return result

    def _sync_session(self, driver):
        """Для страниц на CDN не используем общие куки без домена."""
        self.session.headers['User-Agent'] = driver.execute_script("return navigator.userAgent")
        self.session.cookies.clear()
        if self.use_webview:
            return
        for c in self._login_cookies(driver.get_cookies()):
            self.session.cookies.set(c['name'], c['value'], domain=c['domain'], path=c.get('path', '/'),
                                     secure=True, expires=c.get('expiry'))

    # Новый механизм Com-X (bulk-download.js): getImages отдаёт ссылки на страницы глав пачкой,
    # картинки качаются с CDN, а commit подтверждает скачанные главы и списывает суточную квоту.
    _API = "/engine/ajax/controller.php?mod=api&action="
    _IMG_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')

    @staticmethod
    def _browser_form_post(driver, action, params):
        """POST form-urlencoded из браузера (сессия, защита и user_hash — как у самой страницы).
        params: список пар (ключ, значение); user_hash подставляется из dle_login_hash."""
        if not is_comx_url(driver.current_url):
            raise RuntimeError("В браузере больше не открыта страница Com-X.")
        driver.set_script_timeout(30)
        return driver.execute_async_script(
            """const cb = arguments[arguments.length - 1];
            const p = new URLSearchParams();
            p.append('user_hash', typeof dle_login_hash !== 'undefined' ? dle_login_hash : '');
            (arguments[1] || []).forEach(kv => p.append(kv[0], String(kv[1])));
            fetch(arguments[0], {method: 'POST', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
                headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest'},
                body: p.toString()})
            .then(r => r.text().then(t => cb({status: r.status, text: t})))
            .catch(e => cb({status: 0, text: String(e)}));""",
            urljoin(driver.current_url, ComXDownloadThread._API + action), [list(kv) for kv in params])

    def _download_page(self, url):
        url = urljoin("https://com-x.life/", url)
        parsed = urlparse(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or '\\' in url):
            raise ValueError("Некорректная ссылка на страницу")
        with self.session.get(url, headers={'Referer': 'https://com-x.life/'}, timeout=30, stream=True) as resp:
            resp.raise_for_status()
            content = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                self.check_cancelled()
                content.extend(chunk)
        return bytes(content)

    def _request_manifest(self, driver, news_id, chapter_ids):
        """Ссылки на страницы глав пачки. Бросает RuntimeError с понятным текстом при отказе сайта."""
        params = [('news_id', news_id)] + [('chapter_ids[]', cid) for cid in chapter_ids]
        resp = self._browser_form_post(driver, "bulkdl/getImages", params)
        if resp.get('status') != 200:
            raise RuntimeError(f"сайт ответил HTTP {resp.get('status')}")
        try:
            payload = json.loads(resp['text'])
        except ValueError:
            raise RuntimeError("сайт вернул не JSON") from None
        if payload.get('requires_captcha'):
            raise RuntimeError("сайт просит ввести капчу. Пройдите проверку в браузере и повторите скачивание.")
        if not payload.get('success'):
            raise RuntimeError(payload.get('error') or "сайт отказал в выдаче ссылок")
        data = payload.get('data') or {}
        if not isinstance(data.get('chapters'), list):
            raise RuntimeError("некорректный ответ сайта")
        return data

    def _commit(self, driver, chapter_ids):
        """Подтверждаем только главы, которые полностью записаны на диск."""
        if not chapter_ids:
            return
        response = self._browser_form_post(driver, "bulkdl/commit", [('chapter_ids[]', cid) for cid in chapter_ids])
        if response.get('status') != 200:
            raise RuntimeError(f"Com-X не подтвердил загрузку (HTTP {response.get('status')})")
        if response.get("text"):
            result = json.loads(response["text"])
            if isinstance(result, dict) and result.get("success") is False:
                raise RuntimeError(result.get("error") or "Com-X не подтвердил загрузку")

    def _save_chapter(self, folder, pages):
        """В библиотеке появляется только готовая глава. Незавершённые файлы живут во временной папке."""
        if not isinstance(pages, list) or not pages:
            raise ValueError("Нет списка страниц")
        with self.download_workspace() as workspace:
            part = workspace / folder.name
            part.mkdir()
            for n, url in enumerate(pages, 1):
                self.check_cancelled()
                ext = os.path.splitext(urlparse(url).path)[1].lower()
                if ext not in self._IMG_EXTS:
                    ext = '.jpg'
                content = self._download_page(url)
                self.check_cancelled()
                if not self.valid_image(content):
                    raise ValueError(f"Страница {n} не содержит изображения")
                (part / f"{n:03d}{ext}").write_bytes(content)
            self.check_cancelled()
            folder.parent.mkdir(parents=True, exist_ok=True)
            if folder.exists():
                folder.rmdir()  # только пустая папка, никаких rmtree в библиотеке
            part.rename(folder)

    @classmethod
    def _has_images(cls, folder):
        return folder.is_dir() and any(
            page.is_file() and page.suffix.lower() in cls._IMG_EXTS and page.stat().st_size
            for page in folder.iterdir()
        )

    @classmethod
    def _archived_chapters(cls, archive):
        if not archive.exists():
            return set()
        with zipfile.ZipFile(archive) as zf:
            return {entry.filename.partition('/')[0] for entry in zf.infolist()
                    if entry.file_size and '/' in entry.filename and Path(entry.filename).suffix.lower() in cls._IMG_EXTS}

    def _run_download(self):
        if not is_comx_url(self.url):
            raise ValueError("Нужна ссылка на страницу манги на https://com-x.life/")
        if self.use_webview:
            self._run_webview()
            return
        if not self._load_cookies():
            self._auth_done.clear()
            self._cookies_loaded = False
            self.status.emit("Нужен вход в аккаунт Com-X.")
            self.need_auth.emit()
            for _ in range(720):
                self.check_cancelled()
                if self._auth_done.wait(0.5):
                    break
            self.check_cancelled()
            if not self._cookies_loaded:
                raise RuntimeError(self.auth_error or "Вход в Com-X не выполнен. Войдите в аккаунт и повторите скачивание.")

        driver, data = self._open_manga_page()
        try:
            self._sync_session(driver)
            self._download_chapters(driver, data)
        finally:
            _quit(driver)

    def _run_webview(self):
        """Проверяем вход в самой карточке. После входа открываем её в том же профиле."""
        for attempt in range(2):
            driver = None
            try:
                driver, data = self._open_manga_page()
                if driver.signed_in():
                    self._sync_session(driver)
                    self._download_chapters(driver, data)
                    return
            except ComXLoginRequired:
                pass
            finally:
                _quit(driver)
            if attempt:
                break
            self._cookies_loaded = False
            self._auth_done.clear()
            self.status.emit("Войдите в аккаунт Com-X в окне читалки.")
            self.need_auth.emit()
            for _ in range(720):
                self.check_cancelled()
                if self._auth_done.wait(0.5):
                    break
            self.check_cancelled()
            if not self._cookies_loaded:
                break
        raise ComXPageError(self.auth_error or "Com-X не подтвердил вход в окне читалки.")

    def _download_chapters(self, driver, data):
        self.manga_title = self.safe_name(re.sub(r'[×★✓✔✘®™©]', '_', data.get('title') or ''))
        all_chapters = self._chapters(data)
        if not all_chapters:
            raise ValueError("На странице нет списка глав.")
        chapters = self.filter_chapters(all_chapters, self._chapter_number, lambda ch: ch.get('id'))
        if not chapters:
            raise ValueError(f"Не найдено: {self.describe_filter()}. На сайте главы "
                             f"{self._chapter_number(all_chapters[0])}–{self._chapter_number(all_chapters[-1])}.")

        manga_path = self.output_path(self.manga_title)
        cbz = self.output_path(f"{self.manga_title}.cbz") if self.output_format == "CBZ (архив)" else None
        archived = self._archived_chapters(cbz) if cbz else set()
        ready, todo = [], []
        positions = set()
        for ch in chapters:
            folder = manga_path / f"Ch_{int(ch['posi']):03d}"
            if folder in positions:
                raise ValueError(f"Com-X вернул несколько глав с одинаковой позицией {ch['posi']}.")
            positions.add(folder)
            if folder.name in archived:
                continue
            if folder.resolve().parent != manga_path.resolve():
                raise ValueError("Папка главы выходит за пределы папки манги.")
            if self._has_images(folder):
                ready.append(folder)
            elif folder.exists() and any(folder.iterdir()):
                raise ValueError(f"В папке главы уже есть файлы: {folder}")
            else:
                todo.append((ch, folder))

        total = len(chapters)
        done = total - len(todo)

        def http_status(error):
            code = getattr(getattr(error, 'response', None), 'status_code', None)
            if isinstance(code, int):
                return code
            match = re.search(r'\bHTTP\s+([45]\d\d)\b', str(error), re.I)
            return int(match[1]) if match else None

        def failure_reason(error, fallback):
            # В ответах сайта и исключениях HTTP могут быть ссылки с ключами доступа.
            text = str(error)
            if isinstance(error, (KeyError, TypeError, json.JSONDecodeError)) or 'не JSON' in text:
                return "Некорректный ответ Com-X"
            code = http_status(error)
            if code == 401:
                return "Com-X не принял вход в аккаунт (HTTP 401). Обновите вход"
            if code:
                return f"HTTP {code}"
            if re.search(r'не авторизован|авторизуйтесь|войдите в аккаунт', text, re.I):
                return "Com-X не принял вход в аккаунт. Обновите вход"
            if re.search(r'капч|captcha', text, re.I):
                return "Com-X просит пройти проверку в браузере"
            if re.search(r'\bлимит', text, re.I):
                return "Лимит скачивания по сообщению Com-X"
            if text == "Некорректная ссылка на страницу" or re.fullmatch(r'Страница \d+ не содержит изображения', text):
                return text
            if 'timeout' in type(error).__name__.lower():
                return "Истекло время ожидания ответа"
            if isinstance(error, OSError) and error.errno:
                return f"Ошибка записи файлов (код {error.errno})"
            return fallback

        bulk = data.get('bulkdl') or {}
        batch_size = max(1, min(int(bulk.get('batch') or 10), 10))
        match = re.search(r'/(\d+)-', self.url)
        news_id = data.get('news_id') or (match and match.group(1))
        new_folders = []
        stop_reason = ""
        if todo and bulk.get('blocked'):
            stop_reason = failure_reason(bulk.get('blocked_note'), "Com-X ограничил скачивание")
        elif todo and not news_id:
            stop_reason = "Не удалось определить номер манги на Com-X"

        for start in range(0, len(todo), batch_size):
            if stop_reason:
                break
            self.check_cancelled()
            if start:
                self.wait_before_retry(0.5)
            batch = todo[start:start + batch_size]
            self.status.emit(f"Запрашиваю ссылки на главы {done + 1}–{done + len(batch)} из {total}...")
            try:
                manifest = self._request_manifest(driver, str(news_id), [ch['id'] for ch, _ in batch])
                delivered = {str(c['chapter_id']): c for c in manifest['chapters']
                             if isinstance(c, dict) and 'chapter_id' in c}
            except DownloadCancelled:
                raise
            except Exception as e:
                stop_reason = failure_reason(e, "Не удалось получить ссылки на страницы от Com-X")
                break

            committed = []
            try:
                for ch, folder in batch:
                    self.check_cancelled()
                    number = self._chapter_number(ch)
                    chapter_title = ch.get('title') or f"Глава {number}"
                    pages = delivered.get(str(ch['id']), {}).get('pages')
                    if (not isinstance(pages, list) or not pages
                            or any(not isinstance(page, str) or not page.strip() for page in pages)):
                        stop_reason = stop_reason or f"Com-X не выдал полный список страниц для главы {number}"
                        continue
                    self.progress.emit(done + 1, total, chapter_title)
                    self.status.emit(f"Скачивание: {chapter_title}")
                    try:
                        self._save_chapter(folder, pages)
                    except DownloadCancelled:
                        raise
                    except Exception as e:
                        reason = failure_reason(e, "Не удалось скачать страницу")
                        message = f"Глава {number}: {reason}"
                        logging.warning("Com-X: %s", message)
                        self.status.emit(message)
                        if http_status(e) in (401, 403, 429):
                            stop_reason = message
                            break
                        stop_reason = stop_reason or message
                        continue
                    done += 1
                    new_folders.append(folder)
                    committed.append(ch['id'])
            finally:
                if committed:
                    try:
                        self._commit(driver, committed)
                    except DownloadCancelled:
                        raise
                    except Exception as e:
                        reason = failure_reason(e, "Ошибка подтверждения")
                        failure = f"Com-X не подтвердил скачивание: {reason}"
                        stop_reason = f"{stop_reason}. {failure}" if stop_reason else failure

        self.check_cancelled()
        if not done:
            raise RuntimeError("Не удалось скачать ни одной главы: " + stop_reason + ".")
        if done < total or stop_reason:
            msg = f"Скачано глав: {done} из {total}."
            if stop_reason:
                msg += f" {stop_reason}."
            if done < total:
                msg += " Повторите скачивание, чтобы получить недостающие главы."
            self.warning.emit(msg)

        if cbz and (ready or new_folders):
            self.status.emit("Упаковка выбранных глав в CBZ...")
            # В одном архиве могут быть и старые папки, и главы этого запуска.
            # Удаляем только свои страницы и только после замены архива.
            new_pages = [p for folder in new_folders for p in folder.iterdir()
                         if p.stem.isdigit() and p.suffix.lower() in self._IMG_EXTS and p.is_file()]
            if not self.pack_chapters_to_cbz(cbz, ready + new_folders, lambda folder: folder.name,
                                             keep_existing=True, remove_sources=False):
                raise RuntimeError("В папках глав не осталось страниц для упаковки.")
            for page in new_pages:
                page.unlink(missing_ok=True)
            for folder in new_folders + [manga_path]:
                try:
                    folder.rmdir()
                except OSError:
                    pass
        self.downloaded.emit(self.manga_title, str(cbz or manga_path))
