"""Определение платформы и capabilities приложения."""
from __future__ import annotations

import sys
from enum import Enum
from functools import lru_cache


class Platform(str, Enum):
    WINDOWS = "windows"
    LINUX = "linux"
    MACOS = "macos"
    ANDROID = "android"
    IOS = "ios"
    UNKNOWN = "unknown"


@lru_cache(maxsize=1)
def get_platform() -> Platform:
    # Android: Chaquopy выставляет sys.platform == "android" (это же значение
    # использует pip при выборе toga-android). Проверяем до "linux".
    if sys.platform == "android":
        return Platform.ANDROID
    if hasattr(sys, "getandroidapilevel"):
        return Platform.ANDROID

    # Android/iOS via BeeWare: sys.platform is still linux/darwin, but
    # toga/android markers or env may be set. Detect common cases.
    try:
        # Briefcase sets these
        import os
        if os.environ.get("BRIEFCASE_PLATFORM") == "android" or "ANDROID_ARGUMENT" in os.environ:
            return Platform.ANDROID
        if os.environ.get("BRIEFCASE_PLATFORM") == "iOS":
            return Platform.IOS
    except Exception:
        pass

    p = sys.platform
    if p == "win32":
        return Platform.WINDOWS
    if p == "darwin":
        return Platform.MACOS
    if p.startswith("linux"):
        return Platform.LINUX
    return Platform.UNKNOWN


def supports_system_tray() -> bool:
    """Desktop tray (NotifyIcon / StatusNotifier / NSStatusItem)."""
    return get_platform() in (Platform.WINDOWS, Platform.LINUX, Platform.MACOS)


def supports_tun() -> bool:
    """System-wide TUN/VPN interface."""
    # Android: TUN создаёт VpnService, fd передаётся ядру (XRAY_TUN_FD).
    return get_platform() in (
        Platform.WINDOWS, Platform.LINUX, Platform.MACOS, Platform.ANDROID,
    )


def supports_winforms_tray() -> bool:
    return get_platform() == Platform.WINDOWS


def supports_core_switch() -> bool:
    """Переключение версии ядра в рантайме."""
    return get_platform() in (Platform.WINDOWS, Platform.LINUX, Platform.MACOS)


def supports_autostart() -> bool:
    return get_platform() in (Platform.WINDOWS, Platform.LINUX)


def tun_backend() -> str:
    """wintun | native | vpnservice | none"""
    plat = get_platform()
    if plat == Platform.WINDOWS:
        return "wintun"
    if plat in (Platform.LINUX, Platform.MACOS):
        return "native"
    if plat == Platform.ANDROID:
        return "vpnservice"
    return "none"


def is_mobile() -> bool:
    return get_platform() in (Platform.ANDROID, Platform.IOS)


def is_desktop() -> bool:
    return get_platform() in (Platform.WINDOWS, Platform.LINUX, Platform.MACOS)
