"""Фоновые задачи с возвратом результата в главный поток (через сигнал QThread)."""

import logging

from PyQt6.QtCore import QThread

_alive = set()


class Task(QThread):
    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn
        self.result = self.error = None

    def run(self):
        try:
            self.result = self._fn()
        except Exception as e:  # noqa: BLE001 — любую ошибку отдаём вызывающему
            logging.exception("Фоновая задача завершилась ошибкой")
            self.error = e


def run_async(fn, callback, parent=None):
    """Выполняет fn() в потоке, затем в главном потоке вызывает callback(result, error)."""
    t = Task(fn, parent)
    _alive.add(t)

    def finish():
        _alive.discard(t)
        try:
            callback(t.result, t.error)
        finally:
            t.deleteLater()

    t.finished.connect(finish)
    t.start()
    return t


def wait_for_tasks():
    """После выхода из цикла Qt не уничтожаем объекты с работающими QThread."""
    for task in tuple(_alive):
        task.wait()
