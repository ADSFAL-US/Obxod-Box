"""Тесты разбора geosite.dat и выбора правила по домену."""

from __future__ import annotations

import geo_index


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field(number: int, payload: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(payload)) + payload


def _domain(dtype: int, value: str) -> bytes:
    return _field(1, _varint(dtype)) + _field(2, value.encode())


def _site(name: str, domains: list[tuple[int, str]]) -> bytes:
    body = _field(1, name.encode())
    for dtype, value in domains:
        body += _field(2, _domain(dtype, value))
    return _field(1, body)


def test_parse_and_match(tmp_path):
    data = _site("CATEGORY-GOV-RU", [
        (geo_index.DOMAIN, "gosuslugi.ru"),
        (geo_index.FULL, "mos.ru"),
        (geo_index.PLAIN, "nalog"),
    ])
    path = tmp_path / "geosite.dat"
    path.write_bytes(data)

    geo = geo_index.categories(path)
    assert "CATEGORY-GOV-RU" in geo
    assert len(geo["CATEGORY-GOV-RU"]) == 3

    rules = [
        {"type": "field", "domain": ["geosite:category-gov-ru"],
         "outboundTag": "direct"},
        {"type": "field", "network": "tcp,udp", "balancerTag": "auto-select"},
    ]

    hit = geo_index.decide("www.gosuslugi.ru", rules, geo)
    assert hit["matched"] and hit["outboundTag"] == "direct"
    assert hit["entry"] == "geosite:category-gov-ru"

    assert geo_index.decide("mos.ru", rules, geo)["matched"] is True
    assert geo_index.decide("lknpd.nalog.ru", rules, geo)["matched"] is True
    assert geo_index.decide("ya.ru", rules, geo)["matched"] is False


def test_missing_file_returns_empty(tmp_path):
    assert geo_index.categories(tmp_path / "nope.dat") == {}


def test_entry_forms():
    geo = {"CATEGORY-GOV-RU": [(geo_index.DOMAIN, "gosuslugi.ru")]}
    assert geo_index.entry_matches("a.gosuslugi.ru", "domain:gosuslugi.ru", geo)
    assert geo_index.entry_matches("mos.ru", "full:mos.ru", geo)
    assert geo_index.entry_matches("x-mos.ru", "keyword:mos", geo)
    assert geo_index.entry_matches("mos.ru", "regexp:^mos\\.ru$", geo)
    assert not geo_index.entry_matches("ya.ru", "geosite:category-gov-ru", geo)
