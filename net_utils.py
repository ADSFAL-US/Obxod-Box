# net_utils.py
"""Утилиты: права, Wintun, Xray, geofiles, трансформация конфига."""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

# Колбэк прогресса: progress_cb(downloaded_bytes, total_bytes).
# total_bytes == 0, если сервер не сообщил Content-Length.
ProgressCB = Callable[[int, int], None]


# ══════════════════════════════════════════════════════════════════════
# ПРАВА АДМИНИСТРАТОРА
# ══════════════════════════════════════════════════════════════════════
def is_admin() -> bool:
    if sys.platform != "win32":
        try:
            return os.geteuid() == 0
        except AttributeError:
            return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


_ELEVATED_ENV = "OBXOD_ELEVATED"


def in_admin_group() -> bool:
    """Член ли пользователь группы Administrators (даже с filtered-токеном).

    IsUserAnAdmin() отвечает про текущий токен, а не про членство в группе.
    Разница важна: у стандартного пользователя UAC покажет запрос пароля,
    у администратора — «Да/Нет», а при отключённом UAC запроса не будет вовсе.
    """
    if sys.platform != "win32":
        return False
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.AllocateAndInitializeSid.restype = ctypes.c_bool
        advapi32.CheckTokenMembership.restype = ctypes.c_bool

        class _SidAuthority(ctypes.Structure):
            _fields_ = [("Value", ctypes.c_ubyte * 6)]

        # SECURITY_NT_AUTHORITY (5) + SECURITY_BUILTIN_DOMAIN_RID (32)
        # + DOMAIN_ALIAS_RID_ADMINS (544)
        authority = _SidAuthority((0, 0, 0, 0, 0, 5))
        sid = ctypes.c_void_p()
        if not advapi32.AllocateAndInitializeSid(
            ctypes.byref(authority), 2, 32, 544,
            0, 0, 0, 0, 0, 0, ctypes.byref(sid),
        ):
            return False
        try:
            is_member = ctypes.c_int()
            if not advapi32.CheckTokenMembership(None, sid, ctypes.byref(is_member)):
                return False
            return bool(is_member.value)
        finally:
            advapi32.FreeSid(sid)
    except Exception:
        return False


def elevation_diagnostics() -> str:
    """Почему UAC мог не показаться — одной строкой для лога."""
    parts = [f"admin_group={in_admin_group()}"]
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
        ) as key:
            for name in (
                "EnableLUA",
                "ConsentPromptBehaviorAdmin",
                "ConsentPromptBehaviorUser",
                "PromptOnSecureDesktop",
            ):
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                    parts.append(f"{name}={value}")
                except OSError:
                    pass
    except OSError as e:
        parts.append(f"policy_read_failed={e}")
    return ", ".join(parts)


def _console_hwnd() -> int | None:
    """Окно консоли, чтобы запрос UAC был модальным к нему."""
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        return int(hwnd) or None
    except Exception:
        return None


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIcon", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


# ShellExecuteExW отдаёт настоящую причину отказа через GetLastError,
# а ShellExecuteW — только общий код 5 и для «пользователь нажал Нет»,
# и для «политика запрещает повышение».
ERROR_CANCELLED = 1223
_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_NOASYNC = 0x00000100


def _shell_execute_runas(exe: str, params: str) -> tuple[bool, int]:
    """Запуск с повышением прав. Возвращает (успех, код ошибки Win32)."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.restype = ctypes.c_bool
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]

    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_NOASYNC
    info.hwnd = _console_hwnd()
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = params or None
    info.nShow = 1

    ctypes.set_last_error(0)
    ok = bool(shell32.ShellExecuteExW(ctypes.byref(info)))
    err = ctypes.get_last_error()

    if info.hProcess:
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(info.hProcess))
        except Exception:
            pass
    return ok, err


def relaunch_as_admin() -> bool:
    if sys.platform != "win32":
        return _relaunch_as_admin_linux()

    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = _join_args(sys.argv[1:])
    else:
        exe = sys.executable
        params = _join_args(sys.argv)

    os.environ[_ELEVATED_ENV] = "1"

    try:
        ok, err = _shell_execute_runas(exe, params)
    except Exception as e:
        logger.error("ShellExecuteExW(runas) упал: %s", e)
        os.environ.pop(_ELEVATED_ENV, None)
        return False

    if ok:
        logger.info("UAC принят, дочерний процесс запущен")
        return True

    if err == ERROR_CANCELLED:
        reason = "пользователь отклонил запрос"
    elif err == 5:
        reason = (
            "доступ запрещён без показа запроса — политика UAC "
            "(ConsentPromptBehaviorUser=0) или стандартная учётная запись"
        )
    else:
        reason = f"Win32 error {err}"

    logger.warning(
        "Повышение прав не удалось: %s. %s", reason, elevation_diagnostics(),
    )
    os.environ.pop(_ELEVATED_ENV, None)
    return False


def _relaunch_as_admin_linux() -> bool:
    """Linux: перезапуск через pkexec.

    `env` не используется: pkexec матчит polkit-политику по первому аргументу,
    а флаг OBXOD_ELEVATED выставляет сам start.sh.
    """
    if was_elevated_attempt():
        return False
    if shutil.which("pkexec") is None:
        logger.warning("pkexec не найден — TUN-режим недоступен")
        return False

    import app_paths

    start_sh = app_paths.APP_DIR / "start.sh"
    if not start_sh.exists():
        logger.warning("%s не найден — TUN-режим недоступен", start_sh)
        return False

    cmd = ["pkexec", str(start_sh), *sys.argv[1:]]
    try:
        subprocess.Popen(cmd, close_fds=True)
    except Exception as e:
        logger.error("pkexec не запустился: %s", e)
        return False
    logger.info("pkexec запущен, дочерний процесс стартует")
    return True


def _join_args(args: list[str]) -> str:
    out = []
    for a in args:
        if not a:
            out.append('""')
            continue
        if " " in a or '"' in a:
            out.append('"' + a.replace('"', r'\"') + '"')
        else:
            out.append(a)
    return " ".join(out)


def was_elevated_attempt() -> bool:
    return os.environ.get(_ELEVATED_ENV) == "1"


# ══════════════════════════════════════════════════════════════════════
# ЗАФИКСИРОВАННЫЕ ВЕРСИИ
# ══════════════════════════════════════════════════════════════════════
XRAY_VERSION = "26.9.9"

# Снимок релизов XTLS/Xray-core на момент сборки этого клиента.
# (версия, prerelease) — флаг взят из GitHub Releases.
# Порядок: новые сверху. Меняется ТОЛЬКО при выпуске новой версии клиента.
XRAY_RELEASES: tuple[tuple[str, bool], ...] = (
    ("26.11.9", False), ("26.10.31", False), ("26.10.21", False),
    ("26.9.30", True), ("26.9.9", False), ("26.7.28", True),
    ("26.7.11", True), ("26.6.27", True), ("26.6.22", True),
    ("26.6.1", True), ("26.5.9", True), ("26.5.3", True),
    ("26.4.25", True), ("26.4.17", True), ("26.4.15", True),
    ("26.4.13", True), ("26.3.27", False), ("26.3.23", True),
    ("26.2.6", False), ("26.2.4", True), ("26.2.2", True),
    ("26.1.31", True), ("26.1.23", False), ("26.1.18", True),
    ("26.1.13", True), ("25.12.8", False), ("25.12.2", True),
    ("25.12.1", True), ("25.10.15", False), ("25.9.11", False),
    ("25.9.10", True), ("25.9.5", False), ("25.8.31", True),
    ("25.8.29", True), ("25.8.3", False), ("25.7.26", False),
    ("25.7.25", True), ("25.7.24", True), ("25.7.23", True),
    ("25.6.8", False),
)

# Рекомендуемая версия — статическая константа, а не вычисление от
# XRAY_VERSION. XRAY_VERSION остаётся версией, которую скачивает первичная
# установка (download_xray по умолчанию). Обе константы обязаны совпадать —
# это проверяется тестом, но связывать их присваиванием нельзя: иначе
# «рекомендуемая» перестанет быть независимым решением.
RECOMMENDED_XRAY_VERSION = "26.9.9"

# Поддерживаемый диапазон: рекомендуемая ± 2 стабильных релиза.
# Беты в диапазон не входят, но остаются доступными для выбора.
SUPPORTED_XRAY_VERSIONS: tuple[str, ...] = (
    "26.10.31", "26.10.21", "26.9.9", "26.3.27", "26.2.6",
)

WINTUN_VERSION = "0.14.1"
WINTUN_ZIP_URL = f"https://www.wintun.net/builds/wintun-{WINTUN_VERSION}.zip"
WINTUN_ZIP_SHA256 = "07c256185d6ee3652e09fa55c0b673e2624b565e02c4b9091c79ca7d2f24ef51"

GEOIP_URL = (
    "https://github.com/Loyalsoldier/v2ray-rules-dat/releases/"
    "latest/download/geoip.dat"
)
GEOSITE_URL = (
    "https://github.com/Loyalsoldier/v2ray-rules-dat/releases/"
    "latest/download/geosite.dat"
)

_ARCH_MAP = {
    "AMD64": "amd64",
    "x86": "x86",
    "ARM64": "arm64",
    "ARM32": "arm",
}


def _get_arch_folder() -> str:
    """Архитектура для путей внутри архива Wintun (только Windows)."""
    machine = platform.machine().upper()
    if machine in ("AMD64", "X86_64"):
        return _ARCH_MAP["AMD64"]
    if machine in ("X86", "I386", "I686"):
        return _ARCH_MAP["x86"]
    if machine in ("ARM64", "AARCH64"):
        return _ARCH_MAP["ARM64"]
    if machine in ("ARM", "ARMV7L"):
        return _ARCH_MAP["ARM32"]
    logger.warning("Неизвестная архитектура %r, использую amd64", machine)
    return _ARCH_MAP["AMD64"]


def xray_binary_name() -> str:
    """Имя исполняемого файла Xray на текущей платформе."""
    if sys.platform == "win32":
        return "xray.exe"
    return "xray"


def _xray_release_asset() -> str:
    """Имя zip-ассета в релизе XTLS/Xray-core для текущей ОС/архитектуры."""
    machine = platform.machine().upper()
    is_arm64 = machine in ("ARM64", "AARCH64")
    is_arm = machine in ("ARM", "ARMV7L") and not is_arm64

    if sys.platform == "win32":
        if is_arm64:
            return "Xray-windows-arm64-v8a.zip"
        return "Xray-windows-64.zip"
    if sys.platform == "darwin":
        if is_arm64:
            return "Xray-macos-arm64-v8a.zip"
        return "Xray-macos-64.zip"
    # linux и прочее unix-like
    if is_arm64:
        return "Xray-linux-arm64-v8a.zip"
    if is_arm:
        return "Xray-linux-arm32-v7a.zip"
    return "Xray-linux-64.zip"


def xray_zip_url(version: str | None = None) -> str:
    asset = _xray_release_asset()
    version = version or XRAY_VERSION
    return (
        f"https://github.com/XTLS/Xray-core/releases/download/"
        f"v{version}/{asset}"
    )


# ══════════════════════════════════════════════════════════════════════
# СКАЧИВАНИЕ БИНАРНЫХ ЗАВИСИМОСТЕЙ
# ══════════════════════════════════════════════════════════════════════
def _urlretrieve_with_progress(
    url: str,
    dest: Path,
    progress_cb: ProgressCB | None = None,
) -> None:
    """urllib.request.urlretrieve с прогресс-колбэком.

    progress_cb(downloaded_bytes, total_bytes) вызывается по мере загрузки.
    Если сервер не сообщил Content-Length, total_bytes == 0.
    Исключения из колбэка проглатываются — прогресс не должен ломать загрузку.
    """
    if progress_cb is None:
        urllib.request.urlretrieve(url, dest)
        return

    # urlretrieve вызывает reporthook(block_num, block_size, total_size).
    # block_size обычно 8192 (для https — chunk от http.client).
    def hook(block_num: int, block_size: int, total_size: int) -> None:
        downloaded = block_num * block_size
        total = total_size if total_size > 0 else 0
        if total > 0 and downloaded > total:
            downloaded = total
        try:
            progress_cb(int(downloaded), int(total))
        except Exception as exc:
            logger.debug("hook: %s", exc)

    urllib.request.urlretrieve(url, dest, reporthook=hook)


def download_wintun(
    dest_dir: Path,
    progress_cb: ProgressCB | None = None,
) -> Path:
    """Скачивает wintun.dll в dest_dir, проверяет SHA256.

    Только Windows: на Linux/macOS TUN использует ядро, Wintun не нужен.
    """
    if sys.platform != "win32":
        raise RuntimeError("Wintun нужен только на Windows.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    dll_path = dest_dir / "wintun.dll"

    if dll_path.exists():
        logger.info("wintun.dll уже существует: %s", dll_path)
        if progress_cb is not None:
            try:
                progress_cb(1, 1)
            except Exception as exc:
                logger.debug("download_wintun: %s", exc)
        return dll_path

    zip_path = dest_dir / f"wintun-{WINTUN_VERSION}.zip"

    logger.info("Скачиваю Wintun %s...", WINTUN_VERSION)
    try:
        _urlretrieve_with_progress(WINTUN_ZIP_URL, zip_path, progress_cb)
    except Exception as e:
        raise RuntimeError(f"Не удалось скачать Wintun: {e}") from e

    sha256 = hashlib.sha256()
    with open(zip_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha256.update(chunk)
    actual_hash = sha256.hexdigest()
    if actual_hash != WINTUN_ZIP_SHA256:
        zip_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Хеш Wintun не совпал! Ожидался {WINTUN_ZIP_SHA256}, "
            f"получен {actual_hash}."
        )
    logger.info("SHA256 Wintun совпал.")

    arch_folder = _get_arch_folder()
    dll_in_zip = f"wintun/bin/{arch_folder}/wintun.dll"
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if dll_in_zip not in zf.namelist():
                raise RuntimeError(
                    f"В архиве нет {dll_in_zip}. "
                    f"Доступные файлы: {zf.namelist()[:10]}..."
                )
            with zf.open(dll_in_zip) as src, open(dll_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as e:
        raise RuntimeError(f"Архив Wintun повреждён: {e}") from e
    finally:
        zip_path.unlink(missing_ok=True)

    logger.info("wintun.dll извлечён в %s", dll_path)
    return dll_path


def download_xray(
    dest_dir: Path,
    progress_cb: ProgressCB | None = None,
) -> Path:
    """Скачивает официальный бинарник Xray в dest_dir. Версия зафиксирована.

    Windows → xray.exe, Linux/macOS → xray (с +x).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    bin_name = xray_binary_name()
    exe_path = dest_dir / bin_name

    if exe_path.exists():
        logger.info("%s уже существует: %s", bin_name, exe_path)
        if progress_cb is not None:
            try:
                progress_cb(1, 1)
            except Exception as exc:
                logger.debug("download_xray: %s", exc)
        return exe_path

    asset = _xray_release_asset()
    zip_path = dest_dir / f"{asset.replace('.zip', '')}-{XRAY_VERSION}.zip"
    url = xray_zip_url()

    logger.info("Скачиваю Xray %s (%s)...", XRAY_VERSION, asset)
    try:
        _urlretrieve_with_progress(url, zip_path, progress_cb)
    except Exception as e:
        raise RuntimeError(f"Не удалось скачать Xray: {e}") from e

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            # Ищем xray.exe или xray (без расширения) в корне или подпапке
            candidates = ("xray.exe", "xray")
            member = next(
                (
                    n for n in names
                    if n in candidates
                    or any(n.endswith("/" + c) for c in candidates)
                ),
                None,
            )
            if member is None:
                raise RuntimeError(
                    f"В архиве Xray нет бинарника. Файлы: {names[:10]}"
                )
            with zf.open(member) as src, open(exe_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as e:
        raise RuntimeError(f"Архив Xray повреждён: {e}") from e
    finally:
        zip_path.unlink(missing_ok=True)

    if sys.platform != "win32":
        try:
            exe_path.chmod(exe_path.stat().st_mode | 0o111)
        except OSError as e:
            logger.warning("Не удалось выставить +x на %s: %s", exe_path, e)

    logger.info("%s извлечён в %s", bin_name, exe_path)
    return exe_path


def download_xray_version(
    version: str,
    dest_dir: Path,
    force: bool = False,
    progress_cb: ProgressCB | None = None,
) -> Path:
    """Скачивает бинарник Xray указанной версии в dest_dir.

    Имя файла содержит версию (`xray-<version>.exe` / `xray-<version>`) —
    это и есть кеш ядер: повторный вызов для той же версии ничего не качает.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    bin_name = xray_binary_name()
    stem, suffix = os.path.splitext(bin_name)
    exe_path = dest_dir / f"{stem}-{version}{suffix}"

    if exe_path.exists() and not force:
        logger.info("%s уже существует: %s", exe_path.name, exe_path)
        if progress_cb is not None:
            try:
                progress_cb(1, 1)
            except Exception as exc:
                logger.debug("download_xray_version: %s", exc)
        return exe_path

    asset = _xray_release_asset()
    zip_path = dest_dir / f"{asset.replace('.zip', '')}-{version}.zip"
    url = xray_zip_url(version)

    logger.info("Скачиваю Xray %s (%s)...", version, asset)
    try:
        _urlretrieve_with_progress(url, zip_path, progress_cb)
    except Exception as e:
        raise RuntimeError(f"Не удалось скачать Xray {version}: {e}") from e

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            candidates = ("xray.exe", "xray")
            member = next(
                (
                    n for n in names
                    if n in candidates
                    or any(n.endswith("/" + c) for c in candidates)
                ),
                None,
            )
            if member is None:
                raise RuntimeError(
                    f"В архиве Xray нет бинарника. Файлы: {names[:10]}"
                )
            with zf.open(member) as src, open(exe_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as e:
        raise RuntimeError(f"Архив Xray повреждён: {e}") from e
    finally:
        zip_path.unlink(missing_ok=True)

    if sys.platform != "win32":
        try:
            exe_path.chmod(exe_path.stat().st_mode | 0o111)
        except OSError as e:
            logger.warning("Не удалось выставить +x на %s: %s", exe_path, e)

    logger.info("%s извлечён в %s", exe_path.name, exe_path)
    return exe_path


def download_geofile(
    url: str,
    dest: Path,
    name: str,
    progress_cb: ProgressCB | None = None,
) -> Path:
    """Скачивает один geo-файл, если его ещё нет."""
    if dest.exists():
        logger.info("%s уже существует: %s", name, dest)
        if progress_cb is not None:
            try:
                progress_cb(1, 1)
            except Exception as exc:
                logger.debug("download_geofile: %s", exc)
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Скачиваю %s...", name)
    try:
        _urlretrieve_with_progress(url, dest, progress_cb)
    except Exception as e:
        logger.warning("Не удалось скачать %s: %s", name, e)
        raise
    logger.info("%s сохранён: %s", name, dest)
    return dest


def download_geofiles(geo_dir: Path, force: bool = False) -> tuple[Path, Path]:
    """Скачивает geoip.dat и geosite.dat в geo_dir (если их нет).

    force=True — скачивать всегда, во временный файл, затем атомарно
    подменять (`os.replace`), чтобы не оставить полузаписанный файл.
    """
    geo_dir.mkdir(parents=True, exist_ok=True)
    geoip = geo_dir / "geoip.dat"
    geosite = geo_dir / "geosite.dat"
    failed: list[str] = []

    for path, url, name in (
        (geoip, GEOIP_URL, "geoip.dat"),
        (geosite, GEOSITE_URL, "geosite.dat"),
    ):
        if path.exists() and not force:
            logger.info("%s уже существует: %s", name, path)
            continue
        if force:
            tmp = path.with_name(path.name + ".tmp")
            try:
                _urlretrieve_with_progress(url, tmp)
                os.replace(tmp, path)
                logger.info("%s обновлён: %s", name, path)
            except Exception as e:
                logger.warning("Не удалось обновить %s: %s", name, e)
                tmp.unlink(missing_ok=True)
                failed.append(name)
            continue
        try:
            download_geofile(url, path, name)
        except Exception as e:
            logger.warning("Не удалось скачать %s: %s", name, e)

    if failed:
        # force=True — явное действие пользователя из UI: молча «получилось»
        # показывать нельзя, иначе он увидит «требуется перезапуск» без
        # обновлённых файлов.
        raise RuntimeError(
            "Не удалось обновить geo-файлы: " + ", ".join(failed)
        )

    return geoip, geosite


# ══════════════════════════════════════════════════════════════════════
# ТРАНСФОРМАЦИЯ XRAY-КОНФИГА ПО РЕЖИМУ
# ══════════════════════════════════════════════════════════════════════
TUN_INBOUND_TAG = "obxod-tun-in"
TUN_INTERFACE_NAME = "obxod-tun"
TUN_GATEWAY_V4 = "172.19.0.1/30"
TUN_GATEWAY_V6 = "fdfe:dcba:9876::1/126"


def _build_tun_inbound(mobile: bool = False) -> dict:
    settings: dict = {
        "name": TUN_INTERFACE_NAME,
        "mtu": 1500,
    }
    if not mobile:
        # Десктоп: Xray сам настраивает маршруты и адреса интерфейса.
        settings["gateway"] = [TUN_GATEWAY_V4, TUN_GATEWAY_V6]
        settings["dns"] = ["1.1.1.1", "8.8.8.8"]
        settings["autoSystemRoutingTable"] = ["0.0.0.0/0", "::/0"]
    # Android: адрес, маршруты и DNS задаёт VpnService, fd приходит из
    # XRAY_TUN_FD. autoOutboundsInterface там не поддерживается ("auto"
    # ядро отвергает), а без него outbound-сокеты идут по системному
    # маршруту — это то, что нужно, т.к. приложение исключено из VPN.
    return {
        "tag": TUN_INBOUND_TAG,
        "protocol": "tun",
        "settings": settings,
        "sniffing": {
            "enabled": True,
            "destOverride": ["http", "tls", "quic"],
        },
    }


def _strip_tun_inbound(config: dict) -> dict:
    inbounds = [
        ib for ib in (config.get("inbounds") or [])
        if ib.get("tag") != TUN_INBOUND_TAG
        and (ib.get("protocol") or "").lower() != "tun"
    ]
    config["inbounds"] = inbounds
    return config


def _has_tun_inbound(config: dict) -> bool:
    for ib in config.get("inbounds") or []:
        if ib.get("tag") == TUN_INBOUND_TAG:
            return True
        if (ib.get("protocol") or "").lower() == "tun":
            return True
    return False


def _resolve_tun_target(cfg: dict) -> tuple[str, str] | None:
    """Определяет, куда направить трафик из TUN-инбаунда.

    Приоритет:
      1. Первый балансировщик (routing.balancers[0].tag) — для авто-выбора.
      2. Первый "боевой" outbound (не freedom/blackhole/dns) — обычный конфиг.
    Возвращает (ключ, значение): ("balancerTag", "auto-select") или
    ("outboundTag", "proxy"). None — если ничего не нашли.
    """
    routing = cfg.get("routing") or {}
    balancers = routing.get("balancers") or []
    if balancers:
        tag = balancers[0].get("tag")
        if tag:
            return "balancerTag", tag

    for ob in cfg.get("outbounds") or []:
        proto = (ob.get("protocol") or "").lower()
        if proto in ("freedom", "blackhole", "dns"):
            continue
        tag = ob.get("tag")
        if tag:
            return "outboundTag", tag

    return None


def apply_mode_to_config(xray_config: dict, mode: str, physical_iface: str | None = None,
                         mobile: bool = False) -> dict:
    import copy
    cfg = copy.deepcopy(xray_config)

    want_tun = mode in ("tun", "both")
    want_proxy = mode in ("proxy", "both")

    _strip_tun_inbound(cfg)

    if not want_proxy:
        keep = []
        for ib in cfg.get("inbounds") or []:
            proto = (ib.get("protocol") or "").lower()
            if proto in ("socks", "http", "mixed"):
                continue
            keep.append(ib)
        cfg["inbounds"] = keep

    if want_tun:
        cfg.setdefault("inbounds", [])
        if not _has_tun_inbound(cfg):
            tun = _build_tun_inbound(mobile=mobile)
            # Явно прописываем физический интерфейс для outbound-трафика Xray
            if physical_iface and not mobile:
                tun["settings"]["autoOutboundsInterface"] = physical_iface
            cfg["inbounds"].append(tun)

        # routing как раньше
        target = _resolve_tun_target(cfg)
        if target is not None:
            key, value = target
            cfg.setdefault("routing", {})
            cfg["routing"].setdefault("rules", [])
            already = any(
                TUN_INBOUND_TAG in (r.get("inboundTag") or [])
                for r in cfg["routing"]["rules"]
            )
            if not already:
                rule = {"type": "field", "inboundTag": [TUN_INBOUND_TAG]}
                rule[key] = value
                cfg["routing"]["rules"].insert(0, rule)

    return cfg


# Транспорты, которым нужна особая подготовка конфига.
XDRIVE_TRANSPORT = "xdrive"


def _xdrive_vless_accounts(ob: dict) -> list[dict]:
    """VLESS-аккаунты outbound-а в обоих стилях записи.

    Xray принимает либо ``settings.vnext[].users[]``, либо упрощённый
    стиль, где ``id``/``encryption`` лежат прямо в ``settings``.
    """
    settings = ob.get("settings") or {}
    accounts: list[dict] = []
    if settings.get("id") or settings.get("encryption"):
        accounts.append(settings)
    for vnext in settings.get("vnext") or []:
        for user in vnext.get("users") or []:
            if isinstance(user, dict):
                accounts.append(user)
    return accounts


def _xdrive_outbound(config: dict) -> dict | None:
    """Первый outbound с транспортом xdrive (или None)."""
    for ob in config.get("outbounds") or []:
        stream = ob.get("streamSettings")
        if not isinstance(stream, dict):
            continue
        net = str(stream.get("network") or stream.get("method") or "").lower()
        if net == XDRIVE_TRANSPORT:
            return ob
    return None


def xdrive_encryption_missing(config: dict) -> bool:
    """True, если xdrive-конфиг идёт без шифрования на уровне транспорта.

    XDRIVE ходит в бакет, а не «просто по сети», поэтому TLS тут ни при
    чём: байты внутри бакета защищает VLESS ``encryption`` (ключ из
    ``xray vlessenc``). Без него трафик в хранилище лежит открытым.
    """
    ob = _xdrive_outbound(config)
    if ob is None:
        return False
    accounts = _xdrive_vless_accounts(ob)
    if not accounts:
        return True
    return all(
        str(a.get("encryption") or "").lower() in ("", "none") for a in accounts
    )


def apply_transport_compat(config: dict) -> dict:
    """Приводит конфиг к требованиям отдельных транспортов.

    XDRIVE (по ``validateXDrive`` в Xray-core):
    * работает только с VLESS и не поддерживает ``flow``/``testpre`` —
      их убираем, иначе ядро откажется стартовать;
    * на клиенте требует включённый Mux.Cool: ``concurrency`` и
      ``xudpConcurrency`` неотрицательные, ``xudpProxyUDP443 != "skip"``.
      Без mux туннель не поднимается, поэтому это проверяем и падаем с
      понятной ошибкой, а не ждём краша ядра.

    ``security``/``tlsSettings`` не трогаем: внутри бакета TLS не
    применяется, и в настройках транспорта он не описывается. Шифрование
    обеспечивает VLESS ``encryption`` — его отсутствие не блокирует
    запуск, но подсвечивается в UI как небезопасный конфиг.
    """
    ob = _xdrive_outbound(config)
    if ob is None:
        return config

    # VLESS-специфика: flow/testpre транспортом не поддерживаются.
    for account in _xdrive_vless_accounts(ob):
        if str(account.get("flow") or ""):
            logger.warning(
                "XDRIVE: VLESS flow=%r не поддерживается — убираю",
                account.get("flow"),
            )
            account["flow"] = ""
        if account.get("testpre"):
            logger.warning("XDRIVE: VLESS testpre не поддерживается — убираю")
            account["testpre"] = 0

    # Mux.Cool обязателен на клиенте — без него не поднимаемся.
    mux = ob.get("mux")
    if not isinstance(mux, dict) or not mux.get("enabled"):
        raise ValueError(
            "XDRIVE: в конфиге нет включённого mux — транспорт без "
            "мультиплексирования не работает. Выберите другой конфиг."
        )
    try:
        concurrency = int(mux.get("concurrency", 0))
    except (TypeError, ValueError):
        concurrency = 0
    if concurrency < 0:
        raise ValueError(
            "XDRIVE: mux.concurrency < 0 отключает мультиплексирование — "
            "транспорт без него не работает. Выберите другой конфиг."
        )
    try:
        xudp = int(mux.get("xudpConcurrency", 0))
    except (TypeError, ValueError):
        xudp = 0
    if xudp < 0:
        raise ValueError(
            "XDRIVE: mux.xudpConcurrency < 0 отключает мультиплексирование — "
            "транспорт без него не работает. Выберите другой конфиг."
        )
    if str(mux.get("xudpProxyUDP443") or "").lower() == "skip":
        raise ValueError(
            'XDRIVE: mux.xudpProxyUDP443="skip" несовместим с транспортом. '
            "Выберите другой конфиг."
        )

    if xdrive_encryption_missing(config):
        logger.warning(
            "XDRIVE: VLESS encryption не задан — трафик в бакете не шифруется "
            "(нужен ключ из `xray vlessenc`)"
        )

    if not isinstance(ob["streamSettings"].get("xdriveSettings"), dict):
        logger.warning(
            "XDRIVE: нет streamSettings.xdriveSettings — "
            "ядру нечего поднимать (нужен service/remoteFolder)"
        )

    return config

    return config


PROXY_INBOUND_PROTOS = frozenset({"socks", "http", "mixed"})
PROXY_DEFAULT_PORT = 10808
PROXY_PORT_RANGE = (10808, 10908)


def local_ipv4() -> str:
    """LAN-адрес устройства (для инструкции MCP-агенту).

    UDP-connect не отправляет пакеты, но заставляет ОС выбрать исходящий
    интерфейс. Без сети возвращаем 127.0.0.1.
    """
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            addr = s.getsockname()[0]
            if addr and not addr.startswith("0."):
                return addr
    except OSError:
        pass
    return "127.0.0.1"


def _port_is_free(port: int) -> bool:
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


def pick_proxy_port(preferred: int = PROXY_DEFAULT_PORT) -> int:
    """Свободный порт для локального прокси.

    На Android 10808 часто занят другим VPN-клиентом, поэтому при конфликте
    берём следующий свободный из диапазона.
    """
    if _port_is_free(preferred):
        return preferred
    lo, hi = PROXY_PORT_RANGE
    for port in range(lo, hi):
        if port != preferred and _port_is_free(port):
            return port
    return preferred


def ensure_proxy_inbound(config: dict, port: int | None = None) -> dict:
    """Гарантирует наличие локального mixed-инбаунда.

    Некоторые конфиги (и тестовые провайдеры) приходят без socks/http/mixed
    инбаундов — тогда ядру нечего слушать и UI не может подключиться.
    """
    for ib in config.get("inbounds") or []:
        if (ib.get("protocol") or "").lower() in PROXY_INBOUND_PROTOS:
            return config
    if port is None:
        port = pick_proxy_port()
    config.setdefault("inbounds", []).append({
        "tag": "obxod-proxy-in",
        "listen": "127.0.0.1",
        "port": port,
        "protocol": "mixed",
        "settings": {"auth": "noauth", "udp": True},
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
    })
    return config


def ensure_stats_api(
    config: dict,
    port: int | None = None,
    *,
    listen: str = "127.0.0.1",
    socket_path: str | None = None,
    stats: list[str] | None = None,
) -> dict:
    """Добавляет api-инбаунд и StatsService для подсчёта трафика.

    Ядро отдаёт счётчики только через gRPC-API, поэтому нужен
    dokodemo-door с тегом api; читаем их через `xray api statsquery`.

    Наружу отдаём только StatsService: HandlerService/LoggerService
    позволяют читать инбаунды/аутбаунды и менять их на лету, поэтому
    приложению они не нужны. На Unix-платформах API слушает unix-сокет
    в приватном каталоге, а не TCP-порт.

    ``stats`` — список включённых пользователем категорий мониторинга.
    В policy.system попадают только нужные счётчики, чтобы не собирать
    лишние данные (безопасность и производительность).
    """
    config["api"] = {
        "tag": "api",
        "services": ["StatsService"],
    }
    config.setdefault("stats", {})
    enabled = set(stats or ())
    policy = config.setdefault("policy", {})
    system = policy.setdefault("system", {})
    # Счётчики инбаундов нужны для трафика TUN/прокси и скорости.
    inbound = bool(enabled & {
        "state", "speed", "volume", "inbound_up", "inbound_down",
        "proxy_up", "proxy_down",
    })
    system["statsInboundUplink"] = inbound
    system["statsInboundDownlink"] = inbound
    system["statsOutboundUplink"] = "outbound_up" in enabled
    system["statsOutboundDownlink"] = "outbound_down" in enabled
    system["statsUserUplink"] = "user_up" in enabled
    system["statsUserDownlink"] = "user_down" in enabled
    if "online_users" in enabled:
        system["statsUserOnline"] = True
    if "system" in enabled:
        system["statsSystem"] = True
    inbounds = config.setdefault("inbounds", [])
    for ib in inbounds:
        if ib.get("tag") == "api":
            if socket_path:
                ib.pop("port", None)
                ib["listen"] = socket_path
            else:
                ib["listen"] = listen
                ib["port"] = port
            return config
    if socket_path:
        inbounds.append({
            "tag": "api",
            "listen": socket_path,
            "protocol": "dokodemo-door",
            "settings": {"address": "127.0.0.1"},
        })
    else:
        inbounds.append({
            "tag": "api",
            "listen": listen,
            "port": port,
            "protocol": "dokodemo-door",
            "settings": {"address": "127.0.0.1"},
        })
    routing = config.setdefault("routing", {})
    rules = routing.setdefault("rules", [])
    if not any("api" in (r.get("inboundTag") or []) for r in rules):
        rules.insert(0, {
            "type": "field",
            "inboundTag": ["api"],
            "outboundTag": "api",
        })
    return config


def apply_proxy_security(
    config: dict,
    *,
    listen: str = "127.0.0.1",
    auth_enabled: bool = True,
    username: str = "obxod",
    password: str = "",
) -> dict:
    """Закрывает локальные прокси-инбаунды паролем и задаёт адрес прослушивания.

    Пароль применяется к socks/mixed через `auth` + `accounts`, к http —
    только через `accounts` (у HTTP-инбаунда нет поля auth).
    """
    if listen not in ("127.0.0.1", "0.0.0.0"):
        listen = "127.0.0.1"

    for ib in config.get("inbounds") or []:
        proto = (ib.get("protocol") or "").lower()
        if proto not in PROXY_INBOUND_PROTOS:
            continue

        ib["listen"] = listen
        settings = ib.get("settings")
        if not isinstance(settings, dict):
            settings = {}
            ib["settings"] = settings

        if proto in ("socks", "mixed"):
            settings["auth"] = "password" if auth_enabled else "noauth"
        else:
            # HTTP-инбаунд не использует поле auth: пустой accounts = без пароля.
            settings.pop("auth", None)

        if auth_enabled and username and password:
            settings["accounts"] = [{"user": username, "pass": password}]
        else:
            settings.pop("accounts", None)

    return config

# ══════════════════════════════════════════════════════════════════════
# ПРЕСЕТЫ МАРШРУТИЗАЦИИ (cfg/routing/*.json)
# ══════════════════════════════════════════════════════════════════════
def list_routing_sets(routing_dir: Path) -> list[dict]:
    """Возвращает список доступных пресетов маршрутизации (без .json)."""
    if not routing_dir.exists():
        return []
    out: list[dict] = []
    for f in sorted(routing_dir.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Не удалось прочитать пресет %s: %s", f, e)
            continue
        out.append({
            "name": f.stem,
            "title": data.get("name") or f.stem,
            "description": data.get("description") or "",
        })
    return out


def load_routing_set(routing_dir: Path, name: str | None) -> dict | None:
    """Загружает один пресет по имени (без расширения)."""
    if not name:
        return None
    # Простейшая защита от path traversal.
    if "/" in name or "\\" in name or ".." in name:
        logger.warning("Недопустимое имя пресета: %r", name)
        return None
    path = routing_dir / f"{name}.json"
    if not path.exists():
        logger.warning("Пресет маршрутизации не найден: %s", path)
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("Ошибка чтения пресета %s: %s", path, e)
        return None
    if not isinstance(data, dict):
        logger.error("Пресет %s должен быть JSON-объектом", path)
        return None
    return data


def _resolve_outbound_targets(cfg: dict) -> dict[str, dict]:
    """Определяет, куда направлять роли proxy / direct / block.

    Возвращает dict role -> {"outboundTag": ...} или {"balancerTag": ...}.
    Для proxy приоритет у балансировщика (если он есть).
    """
    targets: dict[str, dict] = {}

    balancers = (cfg.get("routing") or {}).get("balancers") or []
    proxy_balancer_tag = balancers[0].get("tag") if balancers else None

    proxy_tag: str | None = None
    direct_tag: str | None = None
    block_tag: str | None = None

    for ob in cfg.get("outbounds") or []:
        proto = (ob.get("protocol") or "").lower()
        tag = ob.get("tag")
        if not tag:
            continue
        if proto == "freedom":
            direct_tag = direct_tag or tag
        elif proto == "blackhole":
            block_tag = block_tag or tag
        elif proto == "dns":
            continue
        else:
            proxy_tag = proxy_tag or tag

    if proxy_balancer_tag:
        targets["proxy"] = {"balancerTag": proxy_balancer_tag}
    elif proxy_tag:
        targets["proxy"] = {"outboundTag": proxy_tag}

    targets["direct"] = {"outboundTag": direct_tag or "direct"}
    targets["block"] = {"outboundTag": block_tag or "block"}
    return targets


def apply_routing_to_config(xray_config: dict, routing: dict | None) -> dict:
    """Применяет пресет маршрутизации к runtime-конфигу Xray.

    Правила пресета вставляются В НАЧАЛО routing.rules (перед всеми
    сгенерированными apply_mode_to_config правилами), чтобы whitelist
    имел приоритет над catch-all TUN-правилом.
    """
    import copy
    cfg = copy.deepcopy(xray_config)
    if not routing or not routing.get("rules"):
        return cfg

    targets = _resolve_outbound_targets(cfg)
    if "proxy" not in targets:
        logger.warning("Не найден proxy-outbound — пресет маршрутизации пропущен")
        return cfg

    resolved: list[dict] = []
    for raw in routing["rules"]:
        if not isinstance(raw, dict):
            continue
        role = raw.get("outbound", "proxy")
        if role not in targets:
            logger.warning("Неизвестная роль outbound=%r в пресете", role)
            continue
        rule = {k: v for k, v in raw.items() if k not in ("outbound", "note")}
        rule.update(targets[role])
        resolved.append(rule)

    if not resolved:
        return cfg

    cfg.setdefault("routing", {})
    if routing.get("domainStrategy"):
        cfg["routing"]["domainStrategy"] = routing["domainStrategy"]

    existing = cfg["routing"].get("rules") or []
    cfg["routing"]["rules"] = resolved + existing
    return cfg
