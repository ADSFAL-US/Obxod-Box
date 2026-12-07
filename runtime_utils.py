"""Вспомогательные функции, не зависящие от UI-стека.

Вынесены из `main_window`, чтобы их можно было тестировать без toga.
"""

from __future__ import annotations

from pathlib import Path

LOG_CHUNK_BYTES = 64 * 1024


def read_log_chunk(
    log_file: Path,
    before_bytes: int,
    limit: int,
    chunk_bytes: int = LOG_CHUNK_BYTES,
) -> dict:
    """Читает порцию лога с конца, не загружая файл целиком."""
    try:
        size = log_file.stat().st_size
    except OSError:
        return {"lines": [], "start_offset": 0, "size": 0, "has_more": False}

    end = size - max(0, int(before_bytes))
    if end <= 0:
        return {"lines": [], "start_offset": 0, "size": size, "has_more": False}

    start = max(0, end - chunk_bytes)
    try:
        with open(log_file, "rb") as f:
            f.seek(start)
            data = f.read(end - start)
    except OSError:
        return {"lines": [], "start_offset": start, "size": size, "has_more": start > 0}

    lines = data.decode("utf-8", errors="ignore").splitlines()
    if start > 0 and lines:
        # Первая строка может быть обрезана посередине.
        lines = lines[1:]
    if limit > 0:
        lines = lines[-limit:]
    return {
        "lines": lines,
        "start_offset": start,
        "size": size,
        "has_more": start > 0,
    }


def read_log_tail(log_file: Path, since_size: int) -> dict:
    """Читает новые строки с позиции since_size."""
    try:
        size = log_file.stat().st_size
    except OSError:
        return {"reset": False, "lines": [], "size": 0}

    since_size = max(0, int(since_size))
    if size < since_size:
        # Файл усечён или ротирован — клиенту нужно начать заново.
        return {"reset": True, "lines": [], "size": size}

    try:
        with open(log_file, "rb") as f:
            f.seek(since_size)
            data = f.read()
    except OSError:
        return {"reset": False, "lines": [], "size": size}

    return {
        "reset": False,
        "lines": data.decode("utf-8", errors="ignore").splitlines(),
        "size": size,
    }


def select_active_index(records: list[dict], prev_id: str | None) -> int:
    """Индекс прежнего активного конфига в новых records, либо -1."""
    if not records:
        return -1
    if prev_id:
        for i, record in enumerate(records):
            if record.get("id") == prev_id:
                return i
    return 0
