"""Тесты хранилища пресетов маршрутизации."""

from __future__ import annotations

import json

import pytest

import routing_store


def test_write_read_delete_roundtrip(tmp_path):
    preset = {"name": "T", "rules": [{"type": "field", "domain": ["a.ru"],
                                      "outbound": "direct"}]}
    routing_store.write_preset(tmp_path, "my-preset", preset)
    assert routing_store.read_preset(tmp_path, "my-preset") == preset
    assert routing_store.delete_preset(tmp_path, "my-preset") is True
    assert routing_store.delete_preset(tmp_path, "my-preset") is False


@pytest.mark.parametrize("name", ["../evil", "a/b", "", "a b", "x" * 101])
def test_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(routing_store.PresetError):
        routing_store.preset_path(tmp_path, name)


def test_validate_reports_errors_and_warnings():
    geo = {"CATEGORY-GOV-RU": []}
    result = routing_store.validate_preset({
        "domainStrategy": "Bogus",
        "rules": [
            {"type": "field", "domain": ["geosite:category-gov-ru"],
             "outbound": "direct"},
            {"type": "field", "domain": ["geosite:no-such-cat"],
             "outbound": "nowhere"},
            {"type": "field"},
        ],
    }, geo)
    assert result["ok"] is False
    assert any("domainStrategy" in e for e in result["errors"])
    assert any("nowhere" in e for e in result["errors"])
    assert any("no-such-cat" in w for w in result["warnings"])
    assert any("без условий" in w for w in result["warnings"])
    assert result["rules"] == 3


def test_validate_accepts_good_preset():
    result = routing_store.validate_preset({
        "rules": [{"type": "field", "domain": ["geosite:category-gov-ru"],
                   "outbound": "direct"}],
    })
    assert result["ok"] is True and result["errors"] == []


def test_read_missing_preset(tmp_path):
    with pytest.raises(routing_store.PresetError):
        routing_store.read_preset(tmp_path, "absent")


def test_read_invalid_json(tmp_path):
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(routing_store.PresetError):
        routing_store.read_preset(tmp_path, "bad")


def test_write_is_pretty_and_utf8(tmp_path):
    routing_store.write_preset(tmp_path, "p", {"name": "Госуслуги", "rules": []})
    raw = (tmp_path / "p.json").read_text(encoding="utf-8")
    assert "Госуслуги" in raw and raw.endswith("\n")
    assert json.loads(raw)["name"] == "Госуслуги"
