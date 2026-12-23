"""Разбор geo-файлов Xray и проверка доменов по правилам маршрутизации.

`geosite.dat` — protobuf: GeoSite{name, domains[]}, Domain{type, value}.
Типы доменов Xray: 0 plain (подстрока), 1 regexp, 2 domain (суффикс),
3 full (точное совпадение).

Модуль нужен debug-серверу: показать список категорий и объяснить, какое
правило выбрало бы outbound для конкретного домена, не запуская ядро.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

PLAIN, REGEXP, DOMAIN, FULL = 0, 1, 2, 3

_cache: dict[Path, tuple[float, dict[str, list[tuple[int, str]]]]] = {}
_cache_lock = threading.Lock()


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes) -> Iterator[tuple[int, int, object]]:
    i = 0
    size = len(buf)
    while i < size:
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            value = buf[i:i + length]
            i += length
        elif wire == 5:
            value = buf[i:i + 4]
            i += 4
        elif wire == 1:
            value = buf[i:i + 8]
            i += 8
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, value


def _parse_geosite(data: bytes) -> dict[str, list[tuple[int, str]]]:
    out: dict[str, list[tuple[int, str]]] = {}
    for field, wire, value in _fields(data):
        if field != 1 or wire != 2:
            continue
        name = ""
        domains: list[tuple[int, str]] = []
        for f2, w2, v2 in _fields(value):  # type: ignore[arg-type]
            if f2 == 1 and w2 == 2:
                name = v2.decode("utf-8", "replace")  # type: ignore[union-attr]
            elif f2 == 2 and w2 == 2:
                dtype, dvalue = PLAIN, ""
                for f3, w3, v3 in _fields(v2):  # type: ignore[arg-type]
                    if f3 == 1 and w3 == 0:
                        dtype = int(v3)  # type: ignore[arg-type]
                    elif f3 == 2 and w3 == 2:
                        dvalue = v3.decode("utf-8", "replace")  # type: ignore[union-attr]
                if dvalue:
                    domains.append((dtype, dvalue))
        if name:
            out[name.upper()] = domains
    return out


def categories(path: Path) -> dict[str, list[tuple[int, str]]]:
    """Категории geosite.dat (имя в верхнем регистре → домены).

    Пустой dict, если файла нет или он не читается: вызывающий код должен
    трактовать это как «проверить нечем», а не как ошибку.
    """
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = path.resolve()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] == stat.st_mtime:
            return cached[1]
    try:
        data = path.read_bytes()
        parsed = _parse_geosite(data)
    except Exception as e:
        logger.warning("Не удалось разобрать %s: %s", path, e)
        return {}
    with _cache_lock:
        _cache[key] = (stat.st_mtime, parsed)
    return parsed


def _suffix_match(domain: str, value: str) -> bool:
    value = value.lower().lstrip(".")
    return domain == value or domain.endswith("." + value)


def _match_entries(domain: str, entries: list[tuple[int, str]]) -> bool:
    for dtype, value in entries:
        if dtype == FULL:
            if domain == value.lower():
                return True
        elif dtype == DOMAIN:
            if _suffix_match(domain, value):
                return True
        elif dtype == REGEXP:
            try:
                if re.search(value, domain):
                    return True
            except re.error:
                continue
        else:
            if value.lower() in domain:
                return True
    return False


def entry_matches(
    domain: str,
    entry: str,
    geo: dict[str, list[tuple[int, str]]],
) -> bool:
    """Проверяет один элемент поля `domain` правила Xray."""
    if not isinstance(entry, str):
        return False
    if entry.startswith("geosite:"):
        name = entry.split(":", 1)[1].upper()
        return _match_entries(domain, geo.get(name) or [])
    if entry.startswith("domain:"):
        return _suffix_match(domain, entry[7:])
    if entry.startswith("full:"):
        return domain == entry[5:].lower()
    if entry.startswith("regexp:"):
        try:
            return bool(re.search(entry[7:], domain))
        except re.error:
            return False
    if entry.startswith("keyword:"):
        return entry[8:].lower() in domain
    return _suffix_match(domain, entry)


def decide(
    domain: str,
    rules: list[dict],
    geo: dict[str, list[tuple[int, str]]],
) -> dict:
    """Первое правило, которое поймало бы домен (порядок как в ядре)."""
    domain = (domain or "").strip().lower().rstrip(".")
    if not domain:
        raise ValueError("domain пуст")
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        entries = rule.get("domain") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if entry_matches(domain, entry, geo):
                return {
                    "matched": True,
                    "rule_index": index,
                    "entry": entry,
                    "outboundTag": rule.get("outboundTag"),
                    "balancerTag": rule.get("balancerTag"),
                    "rule": rule,
                }
    return {"matched": False}
