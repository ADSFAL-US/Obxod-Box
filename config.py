"""Система конфигурации приложения."""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

import app_paths
from net_utils import RECOMMENDED_XRAY_VERSION

logger = logging.getLogger(__name__)

VALID_MODES: tuple[str, ...] = ("tun", "proxy", "both")

DEFAULTS: dict[str, Any] = {
    "mode": "tun",
    "active_provider": None,
    "active_config_id": None,
    "xray_loglevel": "warning",
    "xray_log_rotate_minutes": 10,
    # Логи ядра и дамп runtime-конфига по умолчанию выключены: в них
    # остаются детали соединений и копия конфига.
    "xray_log_enabled": False,
    "runtime_config_dump_enabled": False,
    # ── Автопереподключение при смене сети ──
    "network_watch_enabled": True,
    "network_watch_interval": 2,
    "network_auto_reconnect": True,
    "network_restart_on_iface_change": True,
    # ── Локальный прокси ──
    # Пароль генерируется при первом запуске и хранится в app-config.json.
    "proxy_auth_enabled": True,
    "proxy_username": "obxod",
    "proxy_password": "",
    "proxy_listen": "127.0.0.1",
    # ── Пинг конфигов ──
    "ping_url": "https://www.gstatic.com/generate_204",
    "ping_timeout": 5,
    "ping_concurrency": 8,
    # Метод: http (GET через туннель), tcp (TCP через туннель), icmp (до сервера).
    "ping_method": "http",
    # Что учитывать в замере: response (только обмен по прогретому пути)
    # или handshake (установка соединения + запрос).
    "ping_measure": "response",
    # Что отдавать как итог: median / mean / max.
    "ping_aggregate": "median",
    "ping_warmup": True,
    "ping_warmup_count": 3,
    "ping_samples": 5,
    # Порог зелёного для оценки сервера (score в UI).
    "ping_green_ms": 120,
    "ping_green_jitter_ms": 40,
    # ── роутинг ──
    # По умолчанию пресет не выбран: встроенный RU-auto-routing — лишь
    # пример для собственных правил, а не обязательное поведение.
    "routing_set": None,
    # ── автообновления ──
    "auto_update_enabled": True,
    # ── автозапуск и автоподключение ──
    "autostart_enabled": False,
    "autostart_background": True,
    "autoconnect_enabled": False,
    "subscription_auto_update_enabled": True,
    "ping_on_startup": False,
    "ping_after_subscription_update": False,
    # ── маршрутизация: отдельный выключатель, чтобы не терять набор ──
    "routing_enabled": True,
    # ── интерфейс: выбранный дизайн уведомления VPN ──
    "notification_design": "default",
    # ── версия ядра ──
    "xray_version": RECOMMENDED_XRAY_VERSION,
    "xray_version_explicit": False,
    "xray_version_pending_choice": None,
    "xray_snapshot": None,
    # ── онбординг первого запуска ──
    "onboarding_completed": False,
    # ── просьба поставить звезду на GitHub ──
    # Показывается один раз при первом подключении; «Не сейчас» ставит флаг.
    "star_prompt_dismissed": False,
    # ── локальный debug-сервер для MCP-агента ──
    # Порт намеренно запоминающийся: 0xB0D (2831).
    "debug_enabled": True,
    "debug_port": 2831,
    # Список выданных доступов: [{id, name, token, expires_at, created_at}]
    "debug_grants": [],
    # Долговременные сессии MCP: [{username, token, created_at}]
    "debug_sessions": [],
}


class Config:
    def __init__(self, path: Path | None = None) -> None:
        self._path: Path = path or (app_paths.config_dir() / "app-config.json")
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            raw = self._path.read_text(encoding="utf-8")
            file_data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Не удалось прочитать конфиг %s: %s. Использую дефолты.",
                           self._path, exc)
            file_data = {}

        merged = dict(DEFAULTS)
        for key in DEFAULTS:
            if key in file_data:
                merged[key] = file_data[key]

        self._validate(merged)
        need_save = self._ensure_proxy_credentials(merged)
        need_save = self._ensure_debug_config(merged) or need_save
        self._data = merged
        if need_save:
            self.save()

    def save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {k: self._data.get(k, DEFAULTS[k]) for k in DEFAULTS}
            self._path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            if os.name != "nt":
                try:
                    os.chmod(self._path, 0o600)
                except OSError:
                    pass
            app_paths.fix_owner(self._path)
            logger.info("Конфигурация сохранена в %s", self._path)
        except OSError as exc:
            logger.error("Не удалось сохранить конфиг %s: %s", self._path, exc)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        if key == "mode" and value not in VALID_MODES:
            raise ValueError(f"Недопустимый режим: {value!r}. Допустимо: {VALID_MODES}")
        self._data[key] = value

    @property
    def mode(self) -> str:
        return str(self._data.get("mode", DEFAULTS["mode"]))

    @mode.setter
    def mode(self, value: str) -> None:
        self.set("mode", value)

    @property
    def path(self) -> Path:
        return self._path

    def _validate(self, data: dict[str, Any]) -> None:
        mode = data.get("mode")
        if mode is not None and mode not in VALID_MODES:
            logger.warning("В конфиге недопустимый mode=%r. Будет использован дефолт.", mode)
            data["mode"] = DEFAULTS["mode"]

    @staticmethod
    def _generate_proxy_password() -> str:
        return secrets.token_urlsafe(18)

    def _ensure_proxy_credentials(self, data: dict[str, Any]) -> bool:
        """Гарантирует наличие валидных логина/пароля/адреса прокси."""
        changed = False

        username = data.get("proxy_username")
        if (
            not isinstance(username, str)
            or not username.strip()
            or len(username) > 64
            or any(ord(c) < 32 for c in username)
        ):
            data["proxy_username"] = DEFAULTS["proxy_username"]
            changed = True

        password = data.get("proxy_password")
        if (
            not isinstance(password, str)
            or len(password) < 8
            or len(password) > 256
            or any(ord(c) < 32 for c in password)
        ):
            data["proxy_password"] = self._generate_proxy_password()
            changed = True

        if data.get("proxy_listen") not in ("127.0.0.1", "0.0.0.0"):
            data["proxy_listen"] = DEFAULTS["proxy_listen"]
            changed = True

        if not isinstance(data.get("proxy_auth_enabled"), bool):
            data["proxy_auth_enabled"] = DEFAULTS["proxy_auth_enabled"]
            changed = True

        return changed

    def regenerate_proxy_password(self) -> str:
        """Генерирует новый пароль, сохраняет конфиг и возвращает его."""
        password = self._generate_proxy_password()
        self._data["proxy_password"] = password
        self.save()
        return password

    def _ensure_debug_config(self, data: dict[str, Any]) -> bool:
        """Гарантирует корректные настройки debug-сервера."""
        changed = False
        port = data.get("debug_port")
        if not isinstance(port, int) or not (1024 <= port <= 65535):
            data["debug_port"] = DEFAULTS["debug_port"]
            changed = True
        if not isinstance(data.get("debug_enabled"), bool):
            data["debug_enabled"] = DEFAULTS["debug_enabled"]
            changed = True
        grants = data.get("debug_grants")
        if not isinstance(grants, list):
            data["debug_grants"] = []
            changed = True
        sessions = data.get("debug_sessions")
        if not isinstance(sessions, list):
            data["debug_sessions"] = []
            changed = True
        else:
            clean = [
                s for s in sessions
                if isinstance(s, dict) and s.get("token") and s.get("username")
            ]
            if len(clean) != len(sessions):
                data["debug_sessions"] = clean
                changed = True
        return changed
