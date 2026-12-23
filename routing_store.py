"""Хранилище пресетов маршрутизации: чтение, запись, проверка.

Пресет — JSON-объект с полями `name`, `description`, `domainStrategy` и
`rules[]`. В каждом правиле роль `outbound` (proxy/direct/block) заменяется
ядром на реальный тег при применении (см. net_utils.apply_routing_to_config),
поэтому здесь проверяется только корректность роли и ссылок на geo-данные.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

ROLES = ("proxy", "direct", "block")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


class PresetError(ValueError):
    """Пресет не прошёл проверку."""


def _safe_name(name: str) -> str:
    name = (name or "").strip()
    if not _NAME_RE.match(name):
        raise PresetError(
            "Имя пресета: только латиница, цифры, точка, дефис и подчёркивание"
        )
    return name


def preset_path(routing_dir: Path, name: str) -> Path:
    return routing_dir / f"{_safe_name(name)}.json"


def read_preset(routing_dir: Path, name: str) -> dict:
    path = preset_path(routing_dir, name)
    if not path.exists():
        raise PresetError(f"Пресет {name!r} не найден")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise PresetError(f"Не удалось прочитать {name!r}: {e}") from e
    if not isinstance(data, dict):
        raise PresetError("Пресет должен быть JSON-объектом")
    return data


def write_preset(routing_dir: Path, name: str, data: dict) -> Path:
    path = preset_path(routing_dir, name)
    routing_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    logger.info("Пресет маршрутизации записан: %s", path)
    return path


def delete_preset(routing_dir: Path, name: str) -> bool:
    path = preset_path(routing_dir, name)
    if not path.exists():
        return False
    path.unlink()
    logger.info("Пресет маршрутизации удалён: %s", path)
    return True


def validate_preset(
    data: dict,
    geo: dict[str, list[tuple[int, str]]] | None = None,
) -> dict:
    """Проверяет пресет. Возвращает {ok, errors[], warnings[], rules}.

    `geo` — категории geosite.dat; если переданы, неизвестные `geosite:*`
    попадают в warnings (ядро такое правило просто проигнорирует).
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        return {"ok": False, "errors": ["Пресет должен быть JSON-объектом"],
                "warnings": [], "rules": 0}

    rules = data.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("Поле rules должно быть непустым массивом")
        rules = []

    strategy = data.get("domainStrategy")
    if strategy is not None and strategy not in (
        "AsIs", "IPIfNonMatch", "IPOnDemand",
    ):
        errors.append(f"Неизвестный domainStrategy: {strategy!r}")

    for index, rule in enumerate(rules):
        where = f"rules[{index}]"
        if not isinstance(rule, dict):
            errors.append(f"{where}: ожидался объект")
            continue
        role = rule.get("outbound", "proxy")
        if role not in ROLES:
            errors.append(f"{where}: outbound={role!r}, допустимо {ROLES}")
        if not any(k in rule for k in ("domain", "ip", "port", "network",
                                       "inboundTag", "protocol")):
            warnings.append(f"{where}: правило без условий — поймает всё")
        domains = rule.get("domain")
        if domains is not None:
            if not isinstance(domains, list):
                errors.append(f"{where}: domain должен быть массивом")
            else:
                for entry in domains:
                    if not isinstance(entry, str):
                        errors.append(f"{where}: элемент domain не строка")
                        continue
                    if entry.startswith("geosite:") and geo is not None:
                        cat = entry.split(":", 1)[1].upper()
                        if cat not in geo:
                            warnings.append(
                                f"{where}: категория {entry} отсутствует в geosite.dat"
                            )

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "rules": len(rules),
    }
