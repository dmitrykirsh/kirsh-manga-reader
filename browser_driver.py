"""Запуск Selenium-браузера для интерактивной авторизации (MangaLib/HentaiLib/SlashLIB,
Com-X.life, ReadManga/MintManga и зеркала).

Пробует Chrome первым (используя локальный chromedriver.exe рядом с exe,
если он есть, иначе автоматически скачивает через webdriver_manager).
Если Chrome не установлен или не запускается — автоматически пробует Edge
(он есть по умолчанию на любой Windows 10/11, поэтому это надёжный fallback).
"""
import os
import sys
import logging


def _base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_chrome_driver_path():
    local_driver = os.path.join(_base_dir(), "chromedriver.exe")
    return local_driver if os.path.exists(local_driver) else None


def _browser_options(options, headless):
    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1280,900")
    else:
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option('useAutomationExtension', False)
    return options


def _launch_chrome(headless=False):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.chrome.service import Service as ChromeService

    options = _browser_options(ChromeOptions(), headless)

    driver_path = get_chrome_driver_path()
    if not driver_path:
        from webdriver_manager.chrome import ChromeDriverManager
        driver_path = ChromeDriverManager().install()

    return webdriver.Chrome(service=ChromeService(driver_path), options=options)


def _launch_edge(headless=False):
    from selenium import webdriver
    from selenium.common.exceptions import NoSuchDriverException
    from selenium.webdriver.edge.options import Options as EdgeOptions
    from selenium.webdriver.edge.service import Service as EdgeService
    from webdriver_manager.microsoft import EdgeChromiumDriverManager

    options = _browser_options(EdgeOptions(), True) if headless else EdgeOptions()
    try:
        # Selenium Manager подбирает драйвер к установленной версии Edge.
        return webdriver.Edge(options=options)
    except NoSuchDriverException:
        driver_path = EdgeChromiumDriverManager().install()
        return webdriver.Edge(service=EdgeService(driver_path), options=options)


def launch_headless_browser(*, edge_only=False):
    """Браузер без окна для поиска и получения списка глав."""
    if edge_only:
        return _launch_edge(headless=True)
    driver, _ = _launch_browser(headless=True)
    return driver


def launch_authenticated_browser(*, edge_only=False):
    """Возвращает (driver, browser_name). Бросает RuntimeError, если не
    удалось запустить ни Chrome, ни Edge."""
    if edge_only:
        return _launch_edge(), "Edge"
    return _launch_browser(headless=False)


def _launch_browser(headless):
    errors = []

    try:
        return _launch_chrome(headless), "Chrome"
    except Exception as e:
        errors.append(f"Chrome: {e}")
        logging.warning(f"Не удалось запустить Chrome, пробую Edge: {e}")

    try:
        return _launch_edge(headless), "Edge"
    except Exception as e:
        errors.append(f"Edge: {e}")
        logging.error(f"Не удалось запустить Edge: {e}")

    raise RuntimeError(
        "Не удалось запустить ни Chrome, ни Edge. "
        "Установите один из этих браузеров.\n" + "\n".join(errors)
    )
