"""Окно Com-X в Edge WebView2, с отдельным профилем читалки.

Доступ к контролу имеет только STA-поток. В поток загрузки возвращаются
результаты запросов страницы. Сеанс остаётся в профиле WebView2.
"""
import importlib.util
import json
import os
import platform
import sys
import time
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock
from urllib.parse import urlparse


_runtime_lock = Lock()


def profile_dir():
    return Path(os.environ["LOCALAPPDATA"]) / "KirshMangaReader" / "ComXWebView"


def _libraries():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "webview" / "lib"
    package = importlib.util.find_spec("webview")
    if not package or not package.origin:
        raise ImportError("pywebview")
    return Path(package.origin).parent / "lib"


def available():
    if sys.platform != "win32" or not os.environ.get("LOCALAPPDATA"):
        return False
    try:
        return (_libraries() / "Microsoft.Web.WebView2.WinForms.dll").is_file()
    except ImportError:
        return False


def _runtime():
    with _runtime_lock:
        import clr
        lib = _libraries()
        platform_id = "arm64" if platform.machine().lower() == "arm64" else ("x64" if sys.maxsize > 2**32 else "x86")
        loader = lib / "runtimes" / ("win-" + platform_id) / "native"
        if str(loader) not in os.environ["PATH"].split(os.pathsep):
            os.environ["PATH"] += os.pathsep + str(loader)
        for name in ("System.Windows.Forms", "System.Drawing", "System.Threading"):
            clr.AddReference(name)
        for name in ("Core", "WinForms"):
            clr.AddReference(str(lib / ("Microsoft.Web.WebView2." + name + ".dll")))
        from System.Threading import Thread, ThreadStart, ApartmentState
        return Thread, ThreadStart, ApartmentState


class ComXView:
    def __init__(self, *, visible=False, check_cancelled=lambda: None):
        self._check = check_cancelled
        self._visible = visible
        self._closed = Event()
        self._stop = Event()
        self._ready = Future()
        self._commands = Queue()
        self._script_timeout = 30
        self._load_timeout = 30
        self._status = 0
        self._url = ""
        self._seq = 0
        try:
            Thread, ThreadStart, ApartmentState = _runtime()
            self._thread = Thread(ThreadStart(self._run))
            self._thread.IsBackground = True
            self._thread.SetApartmentState(ApartmentState.STA)
            self._thread.Start()
            self._ready.result(12)
        except Exception as exc:
            self._stop.set()
            raise RuntimeError("Не удалось запустить Edge WebView2 для Com-X.") from exc

    def _run(self):
        try:
            self._loop()
        except Exception as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
        finally:
            self._closed.set()

    def _loop(self):
        from System.Windows.Forms import Application, Form, FormStartPosition, DockStyle, Timer
        from Microsoft.Web.WebView2.WinForms import WebView2, CoreWebView2CreationProperties
        from comx_downloader import is_comx_url

        form = Form()
        form.Text = "Kirsh Manga Reader  •  com-x.life — вход"
        form.Width, form.Height = 1140, 790
        form.StartPosition = FormStartPosition.CenterScreen
        if not self._visible:
            # WebView2 обрабатывает переходы после события Load видимой формы.
            # Отключаем ввод и активацию фонового окна для поиска и скачивания.
            form.ShowInTaskbar = False
            form.Enabled = False
            form.Opacity = 0
        view = WebView2()
        props = CoreWebView2CreationProperties()
        props.UserDataFolder = str(profile_dir())
        view.CreationProperties = props
        view.Dock = DockStyle.Fill
        form.Controls.Add(view)
        timer = Timer()
        timer.Interval = 25

        def starting(_, e):
            if not is_comx_url(str(e.Uri)):
                e.Cancel = True
                return
            self._status = 0
            self._url = ""

        def completed(_, e):
            self._status = int(e.HttpStatusCode)
            self._url = str(view.Source)

        def new_window(_, e):
            e.Handled = True

        def initialized(_, e):
            if e.IsSuccess:
                view.CoreWebView2.NewWindowRequested += new_window
            else:
                self._ready.set_exception(RuntimeError("WebView2 не установлен."))
                self._stop.set()

        def loaded(*_):
            timer.Start()
            view.EnsureCoreWebView2Async(None)

        def tick(*_):
            if self._stop.is_set():
                form.Close()
                return
            if not self._ready.done() and view.CoreWebView2:
                self._ready.set_result(True)
            try:
                callback, future = self._commands.get_nowait()
            except Empty:
                return
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(callback(view.CoreWebView2))
                except Exception as exc:
                    future.set_exception(exc)

        view.CoreWebView2InitializationCompleted += initialized
        view.NavigationStarting += starting
        view.NavigationCompleted += completed
        form.Load += loaded
        timer.Tick += tick
        try:
            Application.Run(form)
        finally:
            timer.Dispose()
            view.Dispose()
            form.Dispose()

    def _invoke(self, fn):
        future = Future()
        self._commands.put((fn, future))
        end = time.monotonic() + 10
        while not future.done():
            self._pause()
            if time.monotonic() > end:
                future.cancel()
                raise TimeoutError("Окно Com-X не отвечает.")
        return future.result()

    def _pause(self):
        self._check()
        if self._closed.wait(0.04):
            raise RuntimeError("Окно Com-X закрыто.")

    @property
    def current_url(self):
        if self._closed.is_set():
            raise RuntimeError("Окно Com-X закрыто.")
        return self._url

    @property
    def title(self):
        return self._invoke(lambda core: str(core.DocumentTitle))

    def set_page_load_timeout(self, timeout):
        self._load_timeout = timeout

    def set_script_timeout(self, timeout):
        self._script_timeout = timeout

    def get(self, url):
        from comx_downloader import is_comx_url, ComXPageError, ComXLoginRequired
        if not is_comx_url(url):
            raise ComXPageError("Нужна ссылка на com-x.life.")
        self._url = ""
        self._invoke(lambda core: core.Navigate(url))
        end = time.monotonic() + self._load_timeout
        while not self._url or urlparse(self._url).path.rstrip("/") == "/_c":
            if self._url and self._status in (401, 403, 429):
                break
            if time.monotonic() >= end:
                raise ComXPageError("Com-X не завершил загрузку страницы в Edge.")
            self._pause()
        if not is_comx_url(self._url) or not self._status:
            raise ComXPageError("Не удалось открыть страницу Com-X.")
        if self._status == 401:
            raise ComXLoginRequired("Com-X не принял вход (HTTP 401). Войдите заново.")
        if self._status >= 400:
            raise ComXPageError(f"Com-X не открыл страницу (HTTP {self._status}).")

    def execute_script(self, script, *args):
        from comx_downloader import is_comx_url
        def submit(core):
            if not is_comx_url(str(core.Source)):
                raise RuntimeError("В окне не открыт Com-X.")
            return core.ExecuteScriptAsync("(function(){" + script + "}).apply(null," + json.dumps(args) + ")")
        task = self._invoke(submit)
        end = time.monotonic() + self._script_timeout
        while not task.IsCompleted:
            if time.monotonic() > end:
                raise TimeoutError("Страница Com-X не отвечает.")
            self._pause()
        return json.loads(str(task.Result))

    def execute_async_script(self, script, *args):
        # Один запрос. Проверяем готовность уже начатой операции без повтора POST.
        self._seq += 1
        key = "__kirshReply" + str(self._seq)
        self.execute_script("const key = arguments[0]; const args = Array.from(arguments).slice(1);"
                            "args.push(value => { window[key] = value; });"
                            "(function(){" + script + "}).apply(null, args);", key, *args)
        end = time.monotonic() + self._script_timeout
        while time.monotonic() < end:
            result = self.execute_script("const k=arguments[0], v=window[k]; delete window[k]; return v;", key)
            if result is not None:
                return result
            self._pause()
        raise RuntimeError("Нет ответа Com-X на запрос скачивания.")

    def signed_in(self):
        return bool(self.execute_script(
            """return !!document.querySelector('a[href*="logout"]') &&
                      !document.querySelector('input[type="password"]');"""))

    def quit(self):
        self._stop.set()
        self._closed.wait(4)
