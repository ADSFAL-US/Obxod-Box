"""Каталог статистики Xray, доступной для мониторинга и уведомлений.

Каждый элемент описывает, какие счётчики Xray нужно включить и какие
плейсхолдеры шаблона уведомления он заполняет. Включение/выключение
выполняется на уровне приложения: в API мониторинга попадают только
разрешённые пользователем статы.
"""

from __future__ import annotations

import re
from typing import Any

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")

STATS_CATALOG: list[dict[str, Any]] = [
    {
        "id": "state",
        "label": "Состояние",
        "group": "Приложение",
        "description": "Текущее состояние VPN: «Подключено», «Пауза», «Отключено».",
        "placeholders": ["state"],
    },
    {
        "id": "speed",
        "label": "Скорость",
        "group": "Трафик TUN",
        "description": "Скорость загрузки и отгрузки через TUN-интерфейс, байт/с.",
        "placeholders": ["speed", "speed_down", "speed_up"],
    },
    {
        "id": "volume",
        "label": "Объём трафика",
        "group": "Трафик TUN",
        "description": "Накопленный объём загрузки и отгрузки через TUN за сессию.",
        "placeholders": ["volume", "down", "up", "total"],
    },
    {
        "id": "inbound_up",
        "label": "TUN: отгружено",
        "group": "Трафик TUN",
        "description": "Счётчик uplink TUN-инбаунда obxod-tun-in.",
        "placeholders": ["inbound_up"],
    },
    {
        "id": "inbound_down",
        "label": "TUN: загружено",
        "group": "Трафик TUN",
        "description": "Счётчик downlink TUN-инбаунда obxod-tun-in.",
        "placeholders": ["inbound_down"],
    },
    {
        "id": "proxy_up",
        "label": "Прокси: отгружено",
        "group": "Локальный прокси",
        "description": "Счётчик uplink локального mixed-инбаунда obxod-proxy-in.",
        "placeholders": ["proxy_up"],
    },
    {
        "id": "proxy_down",
        "label": "Прокси: загружено",
        "group": "Локальный прокси",
        "description": "Счётчик downlink локального mixed-инбаунда obxod-proxy-in.",
        "placeholders": ["proxy_down"],
    },
    {
        "id": "outbound_up",
        "label": "Исходящие: отгружено",
        "group": "Аутбаунды",
        "description": "Суммарный uplink по всем outbound-тегам Xray.",
        "placeholders": ["outbound_up"],
    },
    {
        "id": "outbound_down",
        "label": "Исходящие: загружено",
        "group": "Аутбаунды",
        "description": "Суммарный downlink по всем outbound-тегам Xray.",
        "placeholders": ["outbound_down"],
    },
    {
        "id": "user_up",
        "label": "Пользователи: отгружено",
        "group": "Пользователи",
        "description": "Суммарный uplink по пользователям (email) в инбаундах.",
        "placeholders": ["user_up"],
    },
    {
        "id": "user_down",
        "label": "Пользователи: загружено",
        "group": "Пользователи",
        "description": "Суммарный downlink по пользователям (email) в инбаундах.",
        "placeholders": ["user_down"],
    },
    {
        "id": "online_users",
        "label": "Онлайн-сессии",
        "group": "Пользователи",
        "description": "Количество активных онлайн-сессий пользователей Xray.",
        "placeholders": ["online_users"],
    },
    {
        "id": "latency",
        "label": "Пинг и джиттер",
        "group": "Качество",
        "description": (
            "Пинг и джиттер активного туннеля через keep-alive соединение. "
            "На лимитных сетях не измеряется (плейсхолдеры пустые)."
        ),
        "placeholders": ["ping", "jitter", "latency"],
    },
    {
        "id": "system",
        "label": "Системная статистика",
        "group": "Система",
        "description": "Системные счётчики Xray (CPU, память, goroutines и т.п.).",
        "placeholders": ["system"],
    },
]

STATS_BY_ID: dict[str, dict[str, Any]] = {item["id"]: item for item in STATS_CATALOG}

DEFAULT_ENABLED: tuple[str, ...] = ("state", "speed", "volume")


def default_stats() -> dict[str, bool]:
    return {item["id"]: item["id"] in DEFAULT_ENABLED for item in STATS_CATALOG}


def normalize_stats(src: dict | None) -> dict[str, bool]:
    data = src if isinstance(src, dict) else {}
    return {
        item["id"]: bool(data.get(item["id"], item["id"] in DEFAULT_ENABLED))
        for item in STATS_CATALOG
    }


def required_ids(title: str, body: str) -> list[str]:
    """Категории статистики, нужные для плейсхолдеров в шаблонах."""
    used: set[str] = set()
    for template in (title or "", body or ""):
        for match in _PLACEHOLDER_RE.finditer(str(template)):
            used.add(match.group(1))
    out: list[str] = []
    for item in STATS_CATALOG:
        if any(ph in used for ph in item.get("placeholders") or []):
            out.append(item["id"])
    return out


def stats_for_templates(title: str, body: str) -> dict[str, bool]:
    """Автоматический набор статистики по используемым плейсхолдерам."""
    needed = set(required_ids(title, body))
    return {item["id"]: item["id"] in needed for item in STATS_CATALOG}


def enabled_ids(stats: dict | None) -> list[str]:
    normalized = normalize_stats(stats)
    return [item["id"] for item in STATS_CATALOG if normalized.get(item["id"])]


def placeholders_for(stats: dict | None) -> dict[str, str]:
    """Плейсхолдеры, которые заполняются только при включённой статистике."""
    normalized = normalize_stats(stats)
    out: dict[str, str] = {}
    for item in STATS_CATALOG:
        if not normalized.get(item["id"]):
            for ph in item["placeholders"]:
                out[ph] = ""
    return out
