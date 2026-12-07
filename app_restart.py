"""Перезапуск клиента из UI.

Копия логики `dotnet_runtime.restart_app`, но с удалением `--tray` из
аргументов: после смены ядра клиент должен показаться, а не спрятаться в трей.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_APP_DIR = Path(__file__).resolve().parent


def restart_app(strip_tray: bool = True) -> bool:
    """Запускает новый экземпляр и завершает текущий. True — новый запущен."""
    if getattr(sys, "frozen", False):
        args = [sys.executable]
    else:
        args = [sys.executable, str(_APP_DIR / "main.py")]
    extra = list(sys.argv[1:])
    if strip_tray:
        extra = [a for a in extra if a != "--tray"]
    args += extra
    args += ["--wait-pid", str(os.getpid())]

    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )

    try:
        subprocess.Popen(
            args,
            cwd=str(_APP_DIR),
            close_fds=True,
            env=os.environ.copy(),
            creationflags=creationflags,
        )
    except Exception as e:
        logger.warning("restart_app: не удалось перезапустить: %s", e)
        return False

    logger.info("restart_app: перезапуск клиента")
    _exit_now()
    return True


def _exit_now() -> None:
    try:
        logging.shutdown()
    except Exception:
        pass
    try:
        import single_instance

        single_instance.release()
    except Exception as exc:
        logger.debug("restart_app: release мьютекса не удался: %s", exc)
    os._exit(0)
