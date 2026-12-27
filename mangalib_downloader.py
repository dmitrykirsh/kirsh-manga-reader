import re
import time
import logging
from urllib.parse import urlparse

import requests

from download_base import BaseDownloadThread


class _Unavailable(RuntimeError):
    """Временный сбой сервиса не свидетельствует об отказе в авторизации."""

    def __init__(self, status=None, *, timeout=False, images=False):
        source = "Сервер изображений" if images else "Сайт"
        if timeout:
            reason = "не ответил вовремя"
        elif status == 429:
            reason = "ограничил частоту запросов"
        else:
            reason = "временно недоступен"
        code = f" (HTTP {status})" if status else ""
        super().__init__(f"{source} {reason}{code}. Повторите попытку позже.")


class MangaLibDownloadThread(BaseDownloadThread):
    def __init__(self, url, dest_root, token="", output_format="Папки с картинками", chapter_filter=None):
        super().__init__(url, dest_root, output_format=output_format, chapter_filter=chapter_filter)
        self.token = token
        self.session_rejected = False

        host = urlparse(url).hostname or ''
        if 'hentailib' in host:
            self.api_url = "https://hapi.hentaicdn.org/api/manga"
            self.img_domains = ["img3h.hentaicdn.org"]
            self.site_id = "4"
        elif 'shlib' in host or 'slashlib' in host:
            # SlashLIB/YaoiLib — тот же движок и API, что у HentaiLib
            # (тоже hapi.hentaicdn.org), только свой Site-Id и картинки
            # лежат на img3.hentaicdn.org (без "h" в имени поддомена).
            # Токен — тот же аккаунт MangaLib, полученный через "Получить токен".
            self.api_url = "https://hapi.hentaicdn.org/api/manga"
            self.img_domains = ["img3.hentaicdn.org"]
            self.site_id = "2"
        else:
            self.api_url = "https://api.cdnlibs.org/api/manga"
            # Запасной список на случай, если /api/constants недоступен (см. _load_image_servers).
            self.img_domains = ["img3.cdnlibs.org", "img2.imglib.info"]
            self.site_id = "1"

    # Порядок серверов как в настройках читалки сайта; "crop" — обрезанные страницы, не берём.
    _SERVER_PRIORITY = ("download", "compress", "main", "secondary")

    def _load_image_servers(self, headers):
        """Актуальные серверы картинок из /api/constants. Сайт периодически меняет домены
        (img4–img8.cdnlibs.org и img3.mixlib.me уже не существуют), а на мёртвых доменах
        каждая страница сначала ждала ошибки DNS/503 и только потом шла на рабочий."""
        try:
            resp = self._api_get(self.api_url.rsplit('/', 1)[0] + "/constants", headers,
                                 params={"fields[]": "imageServers"}, optional=True)
            servers = resp.json().get('data', {}).get('imageServers', []) if resp.status_code == 200 else []
        except (_Unavailable, requests.RequestException, ValueError, TypeError, AttributeError) as e:
            logging.warning(f"MangaLib: не удалось получить список серверов картинок: {e}")
            return
        hosts = []
        for server_id in self._SERVER_PRIORITY:
            for s in servers or []:
                if not isinstance(s, dict):
                    continue
                host = urlparse(s.get('url') or '').hostname
                if (s.get('id') == server_id and self.site_id in map(str, s.get('site_ids') or [])
                        and host and host not in hosts):
                    hosts.append(host)
        if hosts:
            self.img_domains = hosts + [d for d in self.img_domains if d not in hosts]
            logging.info(f"MangaLib: серверы картинок {self.img_domains}")

    def _api_get(self, url, headers, params=None, *, optional=False):
        """Для 429 сохраняем пять попыток. При 5xx или таймауте повторяем один раз."""
        last_status = None
        for attempt in range(5):
            self.check_cancelled()
            # У /constants есть запасные адреса. После сбоя даём основному API
            # ещё один короткий шанс, не ждём по 15 секунд на каждой главе.
            short = optional or (attempt > 0 and last_status != 429)
            try:
                resp = requests.get(url, params=params, headers=headers, timeout=(5, 5 if short else 15))
            except requests.Timeout:
                self.check_cancelled()
                if optional or attempt:
                    raise _Unavailable(last_status if last_status != 429 else None, timeout=True) from None
                self.wait_before_retry(1)
                continue
            except requests.ConnectionError:
                self.check_cancelled()
                raise _Unavailable() from None
            self.check_cancelled()
            if resp.status_code == 401 and self.token:
                self.session_rejected = True
            last_status = resp.status_code
            if last_status != 429 and last_status < 500:
                return resp
            if attempt == 4 or (last_status != 429 and (optional or attempt)):
                raise _Unavailable(last_status)
            wait = resp.headers.get('Retry-After', '').strip()
            delay = 2 * (attempt + 1) if last_status == 429 else 1
            if wait.isdigit():
                delay = min(float(wait), 30)
                # Не задерживаем очередь и не повторяем раньше, чем разрешил сервер.
                if last_status != 429 and delay > 5:
                    raise _Unavailable(last_status)
            self.wait_before_retry(delay)

    def _slug(self):
        m = re.search(r'/manga/([^/?#]+)', self.url)
        return re.sub(r'[^a-zA-Z0-9\-_]', '', m.group(1)) if m else ''

    def _headers(self):
        origin = "https://hentailib.me" if self.site_id == "4" else "https://mangalib.me"
        headers = {
            "Origin": origin,
            "Referer": origin + "/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
            "Site-Id": self.site_id,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def session_status(self):
        """HTTP-статус текущего входа. Не читаем и не сохраняем данные профиля."""
        self.check_cancelled()
        endpoint = self.api_url.rsplit('/', 1)[0] + "/auth/me"
        try:
            with requests.get(endpoint, headers=self._headers(), timeout=10,
                              allow_redirects=False, stream=True) as resp:
                if resp.status_code == 401 and self.token:
                    self.session_rejected = True
                return resp.status_code
        except requests.RequestException:
            return None

    def _chapter_login_error(self, status):
        # У HentaiLib список глав виден гостям, а /chapter иногда отдаёт 404.
        # Сохранённый вход проверяем только один раз и только при отказе.
        if self.site_id != "4" or status not in (401, 403, 404):
            return ""
        if self.token and status != 401 and not self._session_checked:
            self._session_checked = True
            status = self.session_status()
        if status != 401:
            return ""
        if not self.token:
            return ("HentaiLib не открыл главу (HTTP 401). "
                    "Войдите в аккаунт MangaLib и повторите скачивание.")
        self.session_rejected = True
        return ("HentaiLib не принял сохранённый токен (HTTP 401). "
                "Нажмите «Обновить токен» и войдите в аккаунт MangaLib заново.")

    def _fetch_chapters(self, slug, headers):
        """(HTTP-статус, [{'key', 'vol', 'num', 'name', 'title'}]) — главы от первой к последней."""
        resp = self._api_get(f"{self.api_url}/{slug}/chapters", headers)
        if resp.status_code != 200:
            return resp.status_code, []
        data = resp.json()
        chapters_list = []
        if isinstance(data, dict):
            if isinstance(data.get('data'), list):
                chapters_list = data['data']
            elif isinstance(data.get('chapters'), list):
                chapters_list = data['chapters']
        chapters, seen = [], set()
        for ch in chapters_list:
            if not isinstance(ch, dict):
                continue
            vol = self.safe_name(ch.get('volume') or '0')
            num = self.safe_name(ch.get('number', '0'))
            if (vol, num) in seen:
                continue
            seen.add((vol, num))
            chapters.append({
                'key': f"{vol}|{num}",
                'vol': vol,
                'num': num,
                'name': f"Vol.{vol} Ch.{num}",
                'title': (ch.get('name') or '').strip(),
            })
        return 200, chapters

    def list_chapters(self):
        slug = self._slug()
        if not slug:
            raise ValueError("Нужна ссылка на страницу манги вида https://mangalib.me/ru/manga/…")
        status, chapters = self._fetch_chapters(slug, self._headers())
        if status != 200:
            raise RuntimeError(f"сайт вернул HTTP {status}" + ("" if self.token else " — возможно, нужен вход"))
        if not chapters and not self.token:
            raise RuntimeError("глав не видно без входа — войдите в аккаунт MangaLib")
        return [{"key": c['key'],
                 "label": f"Том {c['vol']} · Глава {c['num']}" + (f" — {c['title']}" if c['title'] else ""),
                 "number": c['num']} for c in chapters]

    def _download_chapter_pages(self, pages, folder):
        api_headers = self._headers()
        headers = {
            'Referer': api_headers['Referer'],
            'Origin': api_headers['Origin'],
            'User-Agent': api_headers['User-Agent'],
            'Accept': 'image/webp,image/png,image/jpeg,image/*;q=0.8',
        }
        folder.mkdir(parents=True, exist_ok=True)
        saved = 0
        for i, page in enumerate(pages, 1):
            self.check_cancelled()
            path = page.get('url') if isinstance(page, dict) else page
            if not isinstance(path, str) or not path:
                continue
            # В ответах MangaLib встречаются пути //manga/<slug>/chapters/...
            # Это каталог на сервере картинок, а не адрес хоста «manga».
            if path.startswith('//') and '.' in (urlparse(path).hostname or ''):
                path = 'https:' + path
            if path.startswith(('http://', 'https://')):
                candidates = [path]
            else:
                candidates = [f"https://{host}/{path.lstrip('/')}" for host in self.img_domains]
            unavailable = None
            for url in candidates:
                self.check_cancelled()
                try:
                    resp = requests.get(url, timeout=(5, 5 if unavailable else 15), headers=headers)
                except (requests.Timeout, requests.ConnectionError) as e:
                    self.check_cancelled()
                    unavailable = _Unavailable(timeout=isinstance(e, requests.Timeout), images=True)
                    continue
                except requests.RequestException as e:
                    logging.warning(f"Ошибка загрузки страницы {i}: {e}")
                    continue
                self.check_cancelled()
                if resp.status_code >= 500 or resp.status_code == 429:
                    unavailable = _Unavailable(resp.status_code, images=True)
                    continue
                if resp.status_code != 200 or not self.valid_image(resp.content):
                    logging.warning(f"Некорректная страница {i} (HTTP {resp.status_code})")
                    continue
                mime = resp.headers.get('content-type', '').partition(';')[0]
                ext = {'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif'}.get(mime, 'jpg')
                (folder / f"{i:03d}.{ext}").write_bytes(resp.content)
                saved += 1
                host = urlparse(url).hostname
                if host in self.img_domains and host != self.img_domains[0]:
                    self.img_domains.remove(host)
                    self.img_domains.insert(0, host)
                break
            else:
                if unavailable:
                    raise unavailable
            time.sleep(0.2)
        return saved

    def _run_download(self):
        self._session_checked = False
        with self.download_workspace() as workspace:
            self.status.emit("Получение информации...")

            slug = self._slug()
            if not slug:
                self.error.emit("Нужна ссылка на страницу манги вида https://mangalib.me/ru/manga/…")
                return

            headers = self._headers()
            try:
                resp = self._api_get(f"{self.api_url}/{slug}", headers)
                if resp.status_code != 200:
                    self.error.emit(f"Манга не найдена (HTTP {resp.status_code}). Возможно, нужен токен.")
                    return

                self._load_image_servers(headers)
                manga_name = resp.json().get('data', {}).get('name', 'Unknown')
                manga_name = self.safe_name(re.sub(r'[×★✓✔✘®™©]', '_', manga_name))
                status, all_chapters = self._fetch_chapters(slug, headers)
            except _Unavailable as e:
                self.error.emit(str(e))
                return

            if status != 200:
                self.error.emit(f"Не удалось получить главы (HTTP {status}). Возможно, нужен токен.")
                return
            if not all_chapters:
                if not self.token:
                    self.error.emit("Для этой манги нужна авторизация. Войдите в аккаунт MangaLib.")
                else:
                    self.error.emit("Не удалось найти главы")
                return

            chapters = self.filter_chapters(all_chapters, lambda c: c['num'], lambda c: c['key'])
            if self.chapter_filter:
                self.status.emit(f"Выбрано глав: {len(chapters)}")
            if not chapters:
                self.error.emit(f"Не найдено: {self.describe_filter()}. На сайте главы "
                                f"{all_chapters[0]['num']}–{all_chapters[-1]['num']}.")
                return

            volumes = {}
            for ch in chapters:
                vol = ch['vol']
                if vol not in volumes:
                    volumes[vol] = []
                volumes[vol].append(ch)

            manga_path = self.output_path(manga_name)
            failed_chapters = []
            saved_chapters = 0
            stop_error = ""

            for current_volume, (vol_num, chapters_in_vol) in enumerate(volumes.items(), 1):
                self.status.emit(f"Том {vol_num} ({current_volume}/{len(volumes)})")
                complete_folders = []
                for ch in chapters_in_vol:
                    self.check_cancelled()
                    self.progress.emit(saved_chapters + len(failed_chapters) + 1, len(chapters), ch['name'])

                    self.status.emit(f"Скачивание: {ch['name']}")

                    try:
                        resp = self._api_get(f"{self.api_url}/{slug}/chapter", headers,
                                             params={'volume': ch['vol'], 'number': ch['num']})
                        pages = resp.json().get('data', {}).get('pages', []) if resp.status_code == 200 else []
                    except _Unavailable as e:
                        stop_error = str(e)
                        break
                    except (requests.RequestException, ValueError, AttributeError) as e:
                        logging.warning("MangaLib: %s: %s", ch['name'], e)
                        failed_chapters.append(ch['name'])
                        continue

                    if resp.status_code != 200:
                        stop_error = self._chapter_login_error(resp.status_code)
                        if stop_error:
                            break
                        logging.error(f"Глава {ch['name']}: API вернул HTTP {resp.status_code}")
                        failed_chapters.append(f"{ch['name']} (HTTP {resp.status_code})")
                        continue

                    if not pages:
                        logging.error(f"Глава {ch['name']}: API вернул пустой список страниц.")
                        failed_chapters.append(f"{ch['name']} (нет страниц)")
                        continue

                    folder = workspace / f"vol{vol_num}" / ch['num']
                    try:
                        saved_count = self._download_chapter_pages(pages, folder)
                    except _Unavailable as e:
                        stop_error = str(e)
                        break
                    if self.publish_chapter(manga_path, folder, saved_count, len(pages)):
                        saved_chapters += 1
                        complete_folders.append(folder)
                    else:
                        failed_chapters.append(f"{ch['name']} ({saved_count}/{len(pages)} стр.)")
                    time.sleep(0.5)

                if self.output_format == "CBZ (архив)" and complete_folders:
                    self.status.emit(f"Упаковка тома {vol_num} в CBZ...")
                    self.pack_chapters_to_cbz(
                        manga_path / f"vol{vol_num}.cbz", complete_folders, lambda f: f"Глава {f.name}"
                    )
                if stop_error:
                    break

            self.check_cancelled()
            if stop_error:
                if not saved_chapters:
                    self.error.emit(stop_error)
                    return
                self.warning.emit(f"Скачано {saved_chapters} из {len(chapters)} глав. {stop_error}")
                self.downloaded.emit(manga_name, str(manga_path))
                return
            if saved_chapters == 0:
                sample = "; ".join(failed_chapters[:3])
                hint = (" Если глава доступна только после входа, войдите в аккаунт MangaLib."
                        if self.site_id == "4" and not self.token else "")
                self.error.emit(f"Не удалось полностью скачать ни одной главы. {sample}. "
                                f"Проверьте доступность глав на сайте.{hint}")
                return

            if failed_chapters:
                sample = "; ".join(failed_chapters[:5]) + ("…" if len(failed_chapters) > 5 else "")
                self.warning.emit(f"Не скачалось {len(failed_chapters)} из {len(chapters)} глав ({sample}). "
                                  "Остальное скачано — повторите скачивание позже для недостающих глав.")

            self.downloaded.emit(manga_name, str(manga_path))
