"""Импорт/экспорт конфигов интерфейса через системный проводник.

Desktop: toga OpenFileDialog / SaveFileDialog.
Android: ACTION_OPEN_DOCUMENT / ACTION_CREATE_DOCUMENT через start_activity.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

RESULT_OK = -1


def _is_android() -> bool:
    try:
        from platform_info import Platform, get_platform

        return get_platform() == Platform.ANDROID
    except Exception:
        return False


def _android_activity():
    from java import jclass  # type: ignore

    return jclass("org.beeware.android.MainActivity").singletonThis


def _android_context():
    return _android_activity().getApplicationContext()


def _read_uri_text(uri) -> str:
    resolver = _android_context().getContentResolver()
    stream = resolver.openInputStream(uri)
    if stream is None:
        raise ValueError("не удалось открыть файл")
    try:
        data = bytearray()
        while True:
            b = stream.read()
            if b < 0:
                break
            data.append(b & 0xFF)
        return data.decode("utf-8", errors="replace")
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _write_uri_text(uri, text: str) -> None:
    resolver = _android_context().getContentResolver()
    stream = resolver.openOutputStream(uri)
    if stream is None:
        raise ValueError("не удалось открыть файл для записи")
    try:
        stream.write(text.encode("utf-8"))
        stream.flush()
    finally:
        try:
            stream.close()
        except Exception:
            pass


async def _android_pick_open(app, mime: str = "application/json") -> str | None:
    from java import jclass  # type: ignore

    intent_cls = jclass("android.content.Intent")
    intent = intent_cls(intent_cls.ACTION_OPEN_DOCUMENT)
    intent.addCategory(intent_cls.CATEGORY_OPENABLE)
    intent.setType(mime)

    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def on_result(result_code, data):
        if done.done():
            return
        if result_code != RESULT_OK or data is None:
            done.set_result(None)
            return
        try:
            uri = data.getData()
            if uri is None:
                done.set_result(None)
                return
            done.set_result(_read_uri_text(uri))
        except Exception as e:
            done.set_exception(e)

    impl = getattr(app, "_impl", app)
    impl.start_activity(intent, on_complete=on_result)
    return await done


async def _android_pick_save(app, filename: str, mime: str = "application/json") -> str | None:
    from java import jclass  # type: ignore

    intent_cls = jclass("android.content.Intent")
    intent = intent_cls(intent_cls.ACTION_CREATE_DOCUMENT)
    intent.addCategory(intent_cls.CATEGORY_OPENABLE)
    intent.setType(mime)
    intent.putExtra(intent_cls.EXTRA_TITLE, filename)

    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def on_result(result_code, data):
        if done.done():
            return
        if result_code != RESULT_OK or data is None:
            done.set_result(None)
            return
        try:
            uri = data.getData()
            if uri is None:
                done.set_result(None)
                return
            done.set_result(uri)
        except Exception as e:
            done.set_exception(e)

    impl = getattr(app, "_impl", app)
    impl.start_activity(intent, on_complete=on_result)
    return await done


async def pick_open_text(app, window, title: str = "Выберите файл") -> str | None:
    """Открывает проводник и возвращает текст выбранного файла или None."""
    if _is_android():
        return await _android_pick_open(app)
    import toga

    result = await window.dialog(
        toga.OpenFileDialog(title=title, file_types=["json"])
    )
    if result is None:
        return None
    path = Path(result)
    return path.read_text(encoding="utf-8", errors="replace")


async def pick_save_text(
    app, window, filename: str, text: str, title: str = "Сохранить файл"
) -> bool:
    """Открывает проводник и сохраняет текст в выбранный файл."""
    if _is_android():
        uri = await _android_pick_save(app, filename)
        if uri is None:
            return False
        _write_uri_text(uri, text)
        return True
    import toga

    result = await window.dialog(
        toga.SaveFileDialog(
            title=title,
            suggested_filename=filename,
            file_types=["json"],
        )
    )
    if result is None:
        return False
    Path(result).write_text(text, encoding="utf-8")
    return True
