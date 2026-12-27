import os
import json
import hashlib
import logging
import re
import tempfile
import time
import unicodedata
from difflib import SequenceMatcher

import requests

import mangadex_client as mangadex
import jikan_client as jikan
from app.constants import INFO_CACHE_DIR


def _cache_path(item_path):
    h = hashlib.md5(os.path.abspath(item_path).encode('utf-8')).hexdigest()
    return os.path.join(INFO_CACHE_DIR, f"{h}.json")


def load_cached_info(item_path):
    path = _cache_path(item_path)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else None
    except Exception as e:
        logging.error(f"Не удалось прочитать кэш информации о манге {path}: {e}")
        return None


def cached_info_is_stale(item_path):
    """Раз в сутки обновляем сведения при открытии, в том числе старый кэш без даты."""
    try:
        return time.time() - os.path.getmtime(_cache_path(item_path)) >= 24 * 60 * 60
    except OSError:
        return True


def save_cached_info(item_path, info):
    path = _cache_path(item_path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=INFO_CACHE_DIR, encoding="utf-8", delete=False) as f:
            tmp_path = f.name
            json.dump(info, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception as e:
        logging.error(f"Не удалось сохранить кэш информации о манге {path}: {e}")
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def clear_cached_info(item_path):
    path = _cache_path(item_path)
    if os.path.exists(path):
        try:
            os.remove(path)
        except Exception as e:
            logging.error(f"Не удалось удалить кэш информации о манге {path}: {e}")


def rename_cached_info(old_item_path, new_item_path):
    """Переносит кэш инфы (ключ — md5 пути) на новый путь после переименования
    на диске — иначе кэш остаётся привязан к старому пути и следующий вход в
    мангу выглядит как промах кэша, вызывая повторный автозапрос к MangaDex."""
    old_path = _cache_path(old_item_path)
    new_path = _cache_path(new_item_path)
    if old_path == new_path or not os.path.exists(old_path):
        return
    try:
        os.replace(old_path, new_path)
    except Exception as e:
        logging.error(f"Не удалось перенести кэш информации о манге {old_path} -> {new_path}: {e}")


def _pick_description(desc_dict):
    if not desc_dict:
        return ""
    return desc_dict.get("ru") or desc_dict.get("en") or next(iter(desc_dict.values()), "")


def _pick_genres(tags):
    genres = []
    for t in (tags or []):
        attrs = t.get("attributes", {})
        if attrs.get("group") != "genre":
            continue
        names = attrs.get("name", {})
        name = names.get("en") or next(iter(names.values()), None)
        if name:
            genres.append(name)
    return genres


def _dedup_chapters(raw_chapters):
    seen = set()
    chapters = []
    for ch in raw_chapters:
        attrs = ch.get("attributes", {})
        num = attrs.get("chapter")
        if num in seen:
            continue
        seen.add(num)
        chapters.append({"chapter": num, "title": attrs.get("title") or None})
    return chapters


def from_mangadex(manga_id):
    details = mangadex.get_manga_details(manga_id)
    attrs = details["attributes"]
    info = {
        "source": "mangadex",
        "source_id": manga_id,
        "title": next(iter(attrs["title"].values()), ""),
        "title_ru": attrs["title"].get("ru") or mangadex.get_russian_title(attrs),
        "author": mangadex.get_name_from_relationship(details["relationships"], "author"),
        "artist": mangadex.get_name_from_relationship(details["relationships"], "artist"),
        "genres": _pick_genres(attrs.get("tags")),
        "status": attrs.get("status"),
        "year": attrs.get("year"),
        "description": _pick_description(attrs.get("description")),
        "cover_url": mangadex.get_cover_url(manga_id, details["relationships"]),
        "rating": None,
        "content_rating": attrs.get("contentRating"),
        "last_chapter": attrs.get("lastChapter") or None,
        "mal_url": (f"https://myanimelist.net/manga/{mangadex.get_mal_id(attrs)}" if mangadex.get_mal_id(attrs) else None),
    }
    try:
        info["chapters"] = _dedup_chapters(mangadex.get_chapter_feed(manga_id))
    except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
        # Отдельный запрос на список переводов может завершиться ошибкой,
        # хотя сама карточка уже получена.
        logging.warning("MangaDex: список глав недоступен (%s)", type(e).__name__)
        info["chapters"] = []
        info["feed_unavailable"] = True
    return info


def search_mangadex(query, limit=5):
    """Возвращает сырые результаты поиска (для будущего disambiguation UI); текущий UI берёт первый."""
    return mangadex.search_manga(query, limit=limit)


def _titles_of(result):
    attrs = result["attributes"]
    titles = list(attrs.get("title", {}).values())
    for alt in attrs.get("altTitles", []):
        titles.extend(alt.values())
    return titles


def _normalized(title):
    title = unicodedata.normalize("NFKC", title).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", title))


def _title_score(result, query):
    """Точное название и расшифровка аббревиатуры важнее совпадения части названия."""
    best = 0
    for title in _titles_of(result):
        name = _normalized(title)
        if not name or not query:
            continue
        if name == query:
            return 3
        words = name.split()
        # «GTO: Great Teacher Onizuka» подходит и для GTO, и для полного
        # названия. У продолжений вроде «GTO: Paradise Lost» инициалы другие.
        if (len(words) >= 3 and words[0] == "".join(w[0] for w in words[1:])
                and query in (words[0], " ".join(words[1:]))):
            return 3
        ratio = SequenceMatcher(None, name, query).ratio()
        if min(len(name), len(query)) >= 5 and ratio >= 0.84:
            best = max(best, 2 + ratio)  # одна-две опечатки в длинном названии
        elif query in name or name in query:
            best = max(best, 1 + ratio)
    return best


def _suffix_query(folder_name):
    """Если папка названа по конвенции 'Автор - Название' (например
    'Miura Kentarou - Berserk'), возвращает часть после последнего ' - '.
    Короткие суффиксы (<=3 символов, например 'Tokyo Ghoul - re' -> 're') не
    возвращаются, чтобы не подменять тире, которое является частью самого названия."""
    if " - " not in folder_name:
        return None
    suffix = folder_name.rsplit(" - ", 1)[-1].strip()
    return suffix if len(suffix) > 3 else None


def search_mangadex_best(folder_name, limit=1, *, volume_count=0):
    """Ранжируем несколько кандидатов даже для карточки с одним результатом."""
    def ranked(query, match_name):
        results = mangadex.search_manga(query, limit=max(10, limit))
        needle = _normalized(match_name)

        def rank(item):
            same_volumes = volume_count > 1 and str(item["attributes"].get("lastVolume")) == str(volume_count)
            return _title_score(item, needle), same_volumes

        return sorted(results, key=rank, reverse=True)

    results = ranked(folder_name, folder_name)
    if results and _title_score(results[0], _normalized(folder_name)) >= 2:
        return results[:limit]
    suffix = _suffix_query(folder_name)
    if suffix:
        alternate = ranked(suffix, suffix)
        if alternate and _title_score(alternate[0], _normalized(suffix)) > 0:
            return alternate[:limit]
    elif not results:
        # При опечатке в последнем слове сервис иногда не возвращает ничего.
        # Сокращаем только запрос, а сверяем всегда исходное полное название.
        prefix = folder_name.rpartition(" ")[0].strip()
        if len(prefix) >= 6:
            alternate = ranked(prefix, folder_name)
            return [r for r in alternate if _title_score(r, _normalized(folder_name)) >= 2][:limit]
    return results[:limit]


def _find_by_mal_id(mal_id, search_title):
    """Ищет на MangaDex запись с тем же MAL ID среди результатов поиска по названию
    (включая резервный запрос по части после тире, см. _suffix_query) — так ручная
    ссылка на MyAnimeList работает даже если сам Jikan сейчас недоступен, потому что
    все данные в этом случае берутся с MangaDex, а MAL используется только как
    надёжный идентификатор для выбора ПРАВИЛЬНОГО результата поиска."""
    if not search_title:
        return None
    queries = [search_title]
    suffix = _suffix_query(search_title)
    if suffix:
        queries.append(suffix)

    for query in queries:
        try:
            results = mangadex.search_manga(query, limit=20)
        except Exception as e:
            logging.error(f"Не удалось выполнить поиск на MangaDex для сверки MAL ID: {e}")
            continue
        for r in results:
            if str(mangadex.get_mal_id(r["attributes"]) or "") == str(mal_id):
                return from_mangadex(r["id"])
    return None


def from_mal_smart(url_or_id, search_title=None):
    """Сначала пытается найти тот же тайтл на MangaDex по MAL ID (не зависит от Jikan).
    Если среди результатов поиска по названию папки такого не нашлось — обращается
    к Jikan напрямую (нужен доступный MyAnimeList)."""
    mal_id = jikan.parse_mal_id(url_or_id)
    if not mal_id:
        raise ValueError("Не удалось распознать ID MyAnimeList в ссылке")
    via_mangadex = _find_by_mal_id(mal_id, search_title)
    if via_mangadex:
        return via_mangadex
    return from_mal(url_or_id)


def from_mal(url_or_id):
    mal_id = jikan.parse_mal_id(url_or_id)
    if not mal_id:
        raise ValueError("Не удалось распознать ID MyAnimeList в ссылке")
    data = jikan.get_manga_by_id(mal_id)
    authors = [a["name"] for a in data.get("authors", []) if a.get("name")]
    return {
        "source": "mal",
        "source_id": mal_id,
        "title": data.get("title") or "",
        "title_ru": None,
        "author": ", ".join(authors) if authors else None,
        "artist": None,
        "genres": [g["name"] for g in data.get("genres", [])],
        "status": data.get("status"),
        "year": (data.get("published") or {}).get("prop", {}).get("from", {}).get("year"),
        "description": data.get("synopsis") or "",
        "cover_url": (data.get("images", {}).get("jpg", {}) or {}).get("large_image_url"),
        "rating": data.get("score"),
        "last_chapter": None,
        "content_rating": None,
        "chapters": [],
        "mal_url": data.get("url"),
    }
