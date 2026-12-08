"""Запуск приложения на Android (Chaquopy выполняет run_module)."""

import sys

from main import main


def _run() -> None:
    app = main()
    if app is None:
        sys.exit(0)
    app.main_loop()


_run()
