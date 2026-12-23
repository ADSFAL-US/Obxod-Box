"""Обработчик системной кнопки «назад» на Android.

MainActivity зовёт `handle_back()` из Java: если Python вернул True,
навигация по приложению уже обработана и активность закрывать не нужно.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_handler = None


def set_handler(fn) -> None:
    """Регистрирует обработчик (main_window при старте)."""
    global _handler
    _handler = fn


def handle_back() -> bool:
    """True — «назад» обработан внутри приложения."""
    if _handler is None:
        return False
    try:
        return bool(_handler())
    except Exception as e:
        logger.debug("handle_back: %s", e)
        return False
