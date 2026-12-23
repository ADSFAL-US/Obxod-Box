"""Единственный источник путей приложения: код (read-only) и данные (writable).

Не импортирует toga на уровне модуля: на Android `app.paths` доступен только
после создания `toga.App`, поэтому объект приложения привязывается позже
через `bind()`.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent

_app = None


def bind(app) -> None:
    """Привязывает toga.App. Вызывается первой строкой App.startup."""
    global _app
    _app = app


def _platform() -> str:
    """Платформа без импорта platform_info (избегаем цикла)."""
    if sys.platform == "android" or hasattr(sys, "getandroidapilevel"):
        return "android"
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _real_home() -> Path:
    """Домашний каталог реального пользователя.

    Под pkexec/sudo HOME указывает на /root, а файлы должны принадлежать
    пользователю, который запустил приложение.
    """
    uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
    if uid:
        try:
            import pwd

            return Path(pwd.getpwuid(int(uid)).pw_dir)
        except (ImportError, KeyError, ValueError):
            pass
    return Path.home()


def _xdg(env: str, fallback: str) -> Path:
    value = os.environ.get(env)
    if value:
        return Path(value)
    return _real_home() / fallback


def assets_dir() -> Path:
    return APP_DIR / "assets"


def config_dir() -> Path:
    plat = _platform()
    if plat == "windows":
        return APP_DIR / "cfg"
    if plat == "android":
        if _app is not None:
            return Path(_app.paths.config)
        return APP_DIR / "cfg"
    return _xdg("XDG_CONFIG_HOME", ".config") / "obxod-box"


def data_dir() -> Path:
    plat = _platform()
    if plat == "windows":
        return APP_DIR
    if plat == "android":
        if _app is not None:
            return Path(_app.paths.data)
        return APP_DIR
    return _xdg("XDG_DATA_HOME", ".local/share") / "obxod-box"


def logs_dir() -> Path:
    plat = _platform()
    if plat == "windows":
        return APP_DIR / "logs"
    if plat == "android":
        if _app is not None:
            return Path(_app.paths.logs)
        return APP_DIR / "logs"
    return _xdg("XDG_STATE_HOME", ".local/state") / "obxod-box" / "logs"


def bin_dir() -> Path:
    return data_dir() / "bin"


def geo_dir() -> Path:
    return data_dir() / "geo"


def providers_dir() -> Path:
    return config_dir() / "providers"


def routing_dir() -> Path:
    return config_dir() / "routing"


def notification_designs_dir() -> Path:
    return config_dir() / "ui" / "notification"


def fix_owner(path: Path) -> None:
    """Возвращает владельца файлов реальному пользователю после pkexec."""
    uid = os.environ.get("PKEXEC_UID")
    if not uid:
        return
    try:
        if os.geteuid() != 0:
            return
    except AttributeError:
        return
    try:
        import pwd

        entry = pwd.getpwuid(int(uid))
    except (ImportError, KeyError, ValueError):
        return
    target = Path(path)
    paths = [target]
    if target.is_dir():
        paths = [target, *target.rglob("*")]
    for p in paths:
        try:
            os.chown(p, entry.pw_uid, entry.pw_gid)
        except OSError as e:
            logger.debug("fix_owner(%s): %s", p, e)
