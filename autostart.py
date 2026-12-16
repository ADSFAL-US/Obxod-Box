"""Автозапуск клиента при входе в систему.

v1 — только Windows. Основной механизм — задача планировщика с
`RunLevel Highest` (админка без UAC на каждом входе), фолбэк — ключ
`HKCU\\...\\Run`.

Команда запуска — ровно та же, что у ярлыка: `cmd.exe /c ""<app_dir>\\start.bat""`
(+ `--tray` в фоновом режиме). Прямой запуск `pythonw.exe main.py` запрещён:
без `start.bat` не выполнятся `ensure_runtime` и `sync_requirements`.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

TASK_NAME = "Obxod-BOX"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "Obxod-BOX"

_APP_DIR = Path(__file__).resolve().parent
_START_BAT = _APP_DIR / "start.bat"

_CREATE_NO_WINDOW = 0x08000000


def _supported() -> bool:
    from platform_info import Platform, get_platform

    return sys.platform == "win32" or get_platform() == Platform.LINUX


def _linux_desktop_path() -> Path:
    import app_paths

    return app_paths._real_home() / ".config" / "autostart" / "obxod-box.desktop"


def _linux_desktop_entry(background: bool) -> str:
    import app_paths

    exec_line = f"{app_paths.APP_DIR / 'start.sh'}"
    if background:
        exec_line += " --tray"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Obxod-BOX\n"
        f"Icon={app_paths.assets_dir() / 'icon.png'}\n"
        f"Exec={exec_line}\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def command_line(background: bool) -> str:
    """Команда запуска, идентичная ярлыку (+ `--tray` в фоне)."""
    base = f'cmd.exe /c ""{_START_BAT}""'
    return f"{base} --tray" if background else base


def _run_powershell(script: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )


def _task_exists() -> bool:
    try:
        result = _run_powershell(
            f"if (Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue) "
            "{ exit 0 } else { exit 1 }"
        )
    except Exception as e:
        logger.debug("autostart: проверка задачи не удалась: %s", e)
        return False
    return result.returncode == 0


def _registry_value() -> str | None:
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return str(value)
    except OSError:
        return None


def is_enabled() -> bool:
    """Фактическое состояние ОС (задача или реестр), а не конфиг."""
    if not _supported():
        return False
    if sys.platform != "win32":
        return _linux_desktop_path().exists()
    return _task_exists() or _registry_value() is not None


def _register_task(background: bool) -> bool:
    # Execute — сам cmd.exe, поэтому из команды ярлыка убираем только её имя:
    # `/c` обязателен, иначе cmd.exe откроет интерактивную консоль и
    # start.bat не выполнится.
    args = command_line(background)
    if args.lower().startswith("cmd.exe "):
        args = args[len("cmd.exe "):]
    # Вложенные кавычки в -Argument безопасны: PowerShell получает строку
    # целиком, а не через schtasks /TR.
    script = (
        f"$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '{args}'; "
        "$trigger = New-ScheduledTaskTrigger -AtLogOn "
        '-User "$env:USERDOMAIN\\$env:USERNAME"; '
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -StartWhenAvailable; "
        "$principal = New-ScheduledTaskPrincipal "
        '-UserId "$env:USERDOMAIN\\$env:USERNAME" -LogonType Interactive -RunLevel Highest; '
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action "
        "-Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null"
    )
    try:
        result = _run_powershell(script)
    except Exception as e:
        logger.warning("autostart: регистрация задачи не удалась: %s", e)
        return False
    if result.returncode != 0:
        logger.warning(
            "autostart: Register-ScheduledTask вернул %s: %s",
            result.returncode, (result.stderr or "").strip(),
        )
        return False
    return True


def _unregister_task() -> None:
    try:
        _run_powershell(
            f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false "
            "-ErrorAction SilentlyContinue"
        )
    except Exception as e:
        logger.debug("autostart: снятие задачи не удалось: %s", e)


def _set_registry(background: bool) -> bool:
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command_line(background))
        return True
    except OSError as e:
        logger.warning("autostart: запись в реестр не удалась: %s", e)
        return False


def _delete_registry() -> None:
    try:
        import winreg
    except ImportError:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_VALUE)
    except OSError:
        pass


def enable(background: bool) -> bool:
    """Ставит автозапуск. False — не удалось (или платформа не поддерживается)."""
    if not _supported():
        return False
    if sys.platform != "win32":
        return _linux_enable(background)
    if not _START_BAT.exists():
        logger.warning("autostart: %s не найден — автозапуск не ставится", _START_BAT)
        return False
    if _register_task(background):
        _delete_registry()
        logger.info("autostart: задача планировщика зарегистрирована (background=%s)", background)
        return True
    if _set_registry(background):
        logger.info("autostart: использован ключ реестра (background=%s)", background)
        return True
    return False


def _linux_enable(background: bool) -> bool:
    path = _linux_desktop_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_linux_desktop_entry(background), encoding="utf-8")
    except OSError as e:
        logger.warning("autostart: запись %s не удалась: %s", path, e)
        return False
    logger.info("autostart: XDG-файл записан (background=%s)", background)
    return True


def disable() -> bool:
    """Снимает автозапуск (оба механизма)."""
    if not _supported():
        return False
    if sys.platform != "win32":
        try:
            _linux_desktop_path().unlink()
        except OSError:
            pass
        logger.info("autostart: XDG-файл удалён")
        return True
    _unregister_task()
    _delete_registry()
    logger.info("autostart: автозапуск снят")
    return True


def sync(background: bool) -> bool:
    """Приводит ОС к нужному состоянию (идемпотентно)."""
    if not _supported():
        return False
    if sys.platform != "win32":
        path = _linux_desktop_path()
        expected = _linux_desktop_entry(background)
        try:
            if path.exists() and path.read_text(encoding="utf-8") == expected:
                return True
        except OSError:
            pass
        return _linux_enable(background)
    if not _START_BAT.exists():
        logger.warning("autostart: %s не найден — автозапуск не ставится", _START_BAT)
        return False

    expected = command_line(background)
    if _task_exists():
        # Задача есть — команду переписываем (мог измениться --tray).
        if _register_task(background):
            _delete_registry()
            return True
        return False

    reg_value = _registry_value()
    if reg_value is not None:
        if reg_value == expected:
            return True
        if _set_registry(background):
            return True
        return False

    return enable(background)
