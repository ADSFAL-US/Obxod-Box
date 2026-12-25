"""Дизайны уведомления VPN.

Файлы хранятся в ``<config_dir>/ui/notification/notify-design-{name}.json``.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import app_paths
import xray_stats

logger = logging.getLogger(__name__)

DEFAULT_NAME = "default"
FILE_PREFIX = "notify-design-"
FILE_SUFFIX = ".json"
MAX_NAME_LEN = 64
MAX_TITLE_LEN = 200
MAX_BODY_LEN = 1000

ICONS: list[dict[str, str]] = [
    {
        "id": "shield",
        "label": "Щит",
        "svg": "M12,1L3,5v6c0,5.55 3.84,10.74 9,12 5.16,-1.26 9,-6.45 9,-12V5L12,1z",
    },
    {
        "id": "bolt",
        "label": "Молния",
        "svg": "M13,2L4.5,13.5h6L10,22l8.5,-11.5h-6L13,2z",
    },
    {
        "id": "globe",
        "label": "Глобус",
        "svg": (
            "M12,2C6.48,2 2,6.48 2,12s4.48,10 10,10 10,-4.48 10,-10S17.52,2 12,2z"
            "M11,19.93c-3.95,-0.49 -7,-3.85 -7,-7.93 0,-0.62 0.08,-1.21 0.21,-1.79L9,15v1"
            "c0,1.1 0.9,2 2,2v1.93zM17.9,17.39c-0.26,-0.81 -1,-1.39 -1.9,-1.39h-1v-3"
            "c0,-0.55 -0.45,-1 -1,-1H8v-2h2c0.55,0 1,-0.45 1,-1V7h2c1.1,0 2,-0.9 2,-2v-0.41"
            "c2.93,1.19 5,4.06 5,7.41 0,2.08 -0.8,3.97 -2.1,5.39z"
        ),
    },
    {
        "id": "lock",
        "label": "Замок",
        "svg": (
            "M18,8h-1V6c0,-2.76 -2.24,-5 -5,-5S7,3.24 7,6v2H6c-1.1,0 -2,0.9 -2,2v10"
            "c0,1.1 0.9,2 2,2h12c1.1,0 2,-0.9 2,-2V10c0,-1.1 -0.9,-2 -2,-2z"
            "M12,17c-1.1,0 -2,-0.9 -2,-2s0.9,-2 2,-2 2,0.9 2,2 -0.9,2 -2,2z"
            "M15.1,8H8.9V6c0,-1.71 1.39,-3.1 3.1,-3.1 1.71,0 3.1,1.39 3.1,3.1v2z"
        ),
    },
    {
        "id": "cube",
        "label": "Куб",
        "svg": (
            "M21,16.5c0,0.38 -0.2,0.72 -0.53,0.9l-7.5,4.5c-0.3,0.18 -0.64,0.27 -0.97,0.27"
            "s-0.67,-0.09 -0.97,-0.27l-7.5,-4.5C3.2,17.22 3,16.88 3,16.5V7.5"
            "c0,-0.38 0.2,-0.72 0.53,-0.9l7.5,-4.5c0.3,-0.18 0.64,-0.27 0.97,-0.27"
            "s0.67,0.09 0.97,0.27l7.5,4.5c0.33,0.18 0.53,0.52 0.53,0.9v9z"
            "M12,4.26L5.04,8.44 12,12.62l6.96,-4.18L12,4.26z"
            "M5,10.13v5.62l6,3.6v-5.62l-6,-3.6zM19,10.13l-6,3.6v5.62l6,-3.6v-5.62z"
        ),
    },
    {
        "id": "rocket",
        "label": "Ракета",
        "svg": (
            "M12,2c3,2 5,5 5,9 0,2 -1,4 -2,5H9c-1,-1 -2,-3 -2,-5 0,-4 2,-7 5,-9z"
            "M9,17h6v2H9zM10,20h4v2h-4z"
        ),
    },
]

DEFAULT_DESIGN: dict[str, Any] = {
    "type": "notification",
    "version": 1,
    "name": DEFAULT_NAME,
    "title": "{config} · {total}",
    "body": "{state} · {speed}\n{volume}",
    "icon": "shield",
    "show_pause": True,
    "show_disconnect": True,
    "stats": xray_stats.default_stats(),
}

_ICON_IDS = {item["id"] for item in ICONS}


def safe_name(name: str) -> str:
    raw = str(name or "").strip()
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw)
    raw = raw.strip(" .")
    raw = raw[:MAX_NAME_LEN].strip()
    return raw or DEFAULT_NAME


_safe_name = safe_name


def designs_dir() -> Path:
    return app_paths.notification_designs_dir()


def design_path(name: str) -> Path:
    return designs_dir() / f"{FILE_PREFIX}{_safe_name(name)}{FILE_SUFFIX}"


def normalize_design(design: dict | None, name: str | None = None) -> dict[str, Any]:
    src = design if isinstance(design, dict) else {}
    design_name = _safe_name(name or src.get("name") or DEFAULT_NAME)

    title = src.get("title")
    if not isinstance(title, str):
        title = DEFAULT_DESIGN["title"]
    title = title.strip()[:MAX_TITLE_LEN]

    body = src.get("body")
    if not isinstance(body, str):
        body = DEFAULT_DESIGN["body"]
    body = body[:MAX_BODY_LEN]

    icon = src.get("icon")
    if icon not in _ICON_IDS:
        icon = DEFAULT_DESIGN["icon"]

    # Набор мониторинга определяется автоматически по плейсхолдерам
    # в шаблоне: лишние счётчики не запрашиваются, нужные не теряются.
    stats = xray_stats.stats_for_templates(title, body)

    return {
        "type": "notification",
        "version": 1,
        "name": design_name,
        "title": title,
        "body": body,
        "icon": icon,
        "show_pause": bool(src.get("show_pause", True)),
        "show_disconnect": bool(src.get("show_disconnect", True)),
        "stats": stats,
    }


def ensure_default() -> None:
    directory = designs_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = design_path(DEFAULT_NAME)
    if not path.exists():
        save_design(DEFAULT_NAME, DEFAULT_DESIGN)


def list_designs() -> list[dict[str, Any]]:
    ensure_default()
    directory = designs_dir()
    designs: list[dict[str, Any]] = []
    for path in sorted(directory.glob(f"{FILE_PREFIX}*{FILE_SUFFIX}")):
        name = path.stem[len(FILE_PREFIX):]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Не удалось прочитать дизайн %s: %s", path, exc)
            continue
        designs.append(normalize_design(raw, name))
    designs.sort(key=lambda d: (d["name"] != DEFAULT_NAME, d["name"].lower()))
    return designs


def read_design(name: str) -> dict[str, Any]:
    safe = _safe_name(name)
    path = design_path(safe)
    if not path.is_file():
        if safe == DEFAULT_NAME:
            return normalize_design(DEFAULT_DESIGN, DEFAULT_NAME)
        raise FileNotFoundError(f"нет такого дизайна: {name}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"не удалось прочитать дизайн {name}: {exc}") from exc
    return normalize_design(raw, safe)


def save_design(name: str, design: dict | None) -> dict[str, Any]:
    normalized = normalize_design(design, name)
    directory = designs_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = design_path(normalized["name"])
    path.write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    logger.info("Сохранён дизайн уведомления %r", normalized["name"])
    return normalized


def delete_design(name: str) -> bool:
    safe = _safe_name(name)
    if safe == DEFAULT_NAME:
        raise ValueError("нельзя удалить базовый дизайн")
    path = design_path(safe)
    if not path.is_file():
        return False
    path.unlink()
    logger.info("Удалён дизайн уведомления %r", safe)
    return True


def active_name(config) -> str:
    name = _safe_name(config.get("notification_design") or DEFAULT_NAME)
    if not design_path(name).is_file():
        return DEFAULT_NAME
    return name


def active_design(config) -> dict[str, Any]:
    try:
        return read_design(active_name(config))
    except Exception as exc:
        logger.debug("active_design: %s", exc)
        return normalize_design(DEFAULT_DESIGN, DEFAULT_NAME)


def format_bytes(value: int | float) -> str:
    number = int(value or 0)
    if number < 1024:
        return f"{number} B"
    size = float(number)
    for unit in ("КБ", "МБ", "ГБ", "ТБ"):
        size /= 1024.0
        if size < 1024.0:
            return f"{size:.1f} {unit}"
    return f"{size / 1024.0:.1f} ПБ"


def format_speed(bytes_per_sec: int | float) -> str:
    return format_bytes(bytes_per_sec) + "/с"


def _render_template(template: str, values: dict[str, str]) -> str:
    out = str(template or "")
    for key, value in values.items():
        out = out.replace("{" + key + "}", value)
    return out


def render(
    design: dict | None,
    config_name: str,
    state: str,
    speed_down: int | float,
    speed_up: int | float,
    down: int | float,
    up: int | float,
    extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    d = normalize_design(design)
    config_name = str(config_name or "Obxod-BOX")
    state = str(state or "")
    speed_down_str = format_speed(speed_down)
    speed_up_str = format_speed(speed_up)
    speed = f"↓ {speed_down_str}   ↑ {speed_up_str}"
    down_str = format_bytes(down)
    up_str = format_bytes(up)
    volume = f"Загружено {down_str} · Отгружено {up_str}"
    total = format_bytes(int(down or 0) + int(up or 0))
    values = {
        "config": config_name,
        "note": config_name,
        "state": state,
        "speed": speed,
        "speed_down": speed_down_str,
        "speed_up": speed_up_str,
        "down": down_str,
        "up": up_str,
        "total": total,
        "volume": volume,
    }
    if extra:
        values.update({k: str(v) for k, v in extra.items()})
    # Выключенные статы не должны подставляться в шаблон.
    values.update(xray_stats.placeholders_for(d["stats"]))
    title = _render_template(d["title"], values) or config_name
    body = _render_template(d["body"], values)
    # Переносы строк сохраняем: в свёрнутом виде показываем первую строку,
    # в развёрнутом — весь body (BigTextStyle на Android).
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    content = lines[0] if lines else ""
    return {
        "title": title,
        "content": content,
        "subtext": "",
        "body": body,
        "icon": d["icon"],
        "show_pause": d["show_pause"],
        "show_disconnect": d["show_disconnect"],
        "stats": xray_stats.enabled_ids(d["stats"]),
    }


def sample_preview(design: dict | None) -> dict[str, Any]:
    return render(
        design,
        config_name="🇩🇪 STABLE",
        state="Подключено",
        speed_down=1_250_000,
        speed_up=120_000,
        down=128_000_000,
        up=12_000_000,
        extra={
            "inbound_up": format_bytes(12_000_000),
            "inbound_down": format_bytes(128_000_000),
            "proxy_up": format_bytes(4_000_000),
            "proxy_down": format_bytes(32_000_000),
            "outbound_up": format_bytes(16_000_000),
            "outbound_down": format_bytes(160_000_000),
            "user_up": format_bytes(12_000_000),
            "user_down": format_bytes(128_000_000),
            "online_users": "1",
            "system": "CPU 2% · RAM 48 МБ",
            "ping": "42",
            "jitter": "8",
            "latency": "42 ms",
        },
    )
