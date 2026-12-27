"""Переносимые данные чтения. Файлы книг, обложки и сеансы сайтов остаются на ПК."""

import os
from pathlib import Path, PureWindowsPath


SECTIONS = ("progress", "bookmarks", "metadata", "webtoon_mode", "rtl_mode")


def read_time(data):
    stamp = data.get("updated_at") if isinstance(data, dict) else None
    return stamp if type(stamp) in (float, int) and 0 < stamp < 253402300800 else 0


def _record(kind, value):
    if kind == "progress" and isinstance(value, dict):
        page, total = value.get("page"), value.get("total")
        if type(page) is int and type(total) is int and 0 <= page < total <= 2**31 - 1:
            result = {"page": page, "total": total}
            stamp = read_time(value)
            if stamp:
                result["updated_at"] = stamp
            return result
    elif kind == "bookmarks" and isinstance(value, list):
        return sorted({n for n in value if type(n) is int and 0 <= n < 2**31 - 1}) or None
    elif kind == "metadata" and isinstance(value, dict):
        result = {}
        if value.get("status") in ("reading", "completed", "planned", "dropped"):
            result["status"] = value["status"]
        rating = value.get("rating")
        if type(rating) is int and 1 <= rating <= 5:
            result["rating"] = rating
        return result or None
    elif kind in ("webtoon_mode", "rtl_mode") and value is True:
        return True
    return None


def export_state(config):
    root = Path(config["root_dir"]).absolute()
    payload = {"app": "KirshMangaReader", "format_version": 2}
    for kind in SECTIONS:
        section = payload[kind] = {}
        for path, data in config.get(kind, {}).items():
            try:
                relative = Path(os.path.abspath(path)).relative_to(root)
            except ValueError:
                continue
            record = _record(kind, data)
            if relative.parts and record is not None:
                section[relative.as_posix()] = record
    return payload


def _local_item(root, resolved_root, name):
    # Старые файлы экспорта хранят пути с обратной косой чертой.
    relative = PureWindowsPath(name)
    if relative.anchor or not relative.parts or ".." in relative.parts or ":" in name or "\x00" in name:
        return None
    item = root.joinpath(*relative.parts)
    try:
        resolved = item.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None
    if resolved != resolved_root and resolved.is_relative_to(resolved_root):
        return str(item)
    return None


def import_state(config, payload, replace=False):
    """Версии 1 и 2. Заменяются только явно переданные записи существующих книг."""
    if (not isinstance(payload, dict) or not isinstance(payload.get("progress"), dict)
            or payload.get("app", "KirshMangaReader") != "KirshMangaReader"
            or payload.get("format_version", 1) not in (1, 2)
            or any(not isinstance(payload.get(k, {}), dict) for k in SECTIONS)):
        raise ValueError("Файл не похож на экспорт прогресса Kirsh Manga Reader.")
    root = Path(config["root_dir"]).absolute()
    resolved_root = root.resolve()
    paths = {}
    added = skipped = 0
    for kind in SECTIONS:
        for name, value in payload.get(kind, {}).items():
            if name not in paths:
                paths[name] = _local_item(root, resolved_root, name)
            path = paths[name]
            record = _record(kind, value)
            if path is None or record is None:
                skipped += 1
                continue
            store = config.setdefault(kind, {})
            if not replace and path in store:
                if kind == "bookmarks":
                    record = sorted(set(record).union(store[path]))
                elif kind == "metadata":
                    record.update(store[path])
                else:
                    continue
            if record != store.get(path):
                store[path] = record
                added += 1
    return added, skipped


def move_records(config, old, new=None):
    """При переименовании каталога меняются ключи всех томов и глав внутри него."""
    for kind in SECTIONS:
        store = config.get(kind, {})
        for key in list(store):
            try:
                relative = Path(key).relative_to(old)
            except ValueError:
                continue
            value = store.pop(key)
            if new is not None:
                store[str(Path(new) / relative)] = value
