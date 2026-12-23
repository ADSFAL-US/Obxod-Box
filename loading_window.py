import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path

import toga
from toga.colors import rgb
from toga.constants import WindowState
from toga.style import Pack
from toga.style.pack import COLUMN

import app_paths
from config import Config
from net_utils import (
    GEOIP_URL,
    GEOSITE_URL,
    download_geofile,
    download_wintun,
    download_xray,
)

from auto_update import (
    check_for_update,
    download_installer,
    get_downloads_folder,
    run_installer_silent,
)
from version import __version__ as APP_VERSION

logger = logging.getLogger(__name__)

BG_COLOR = (45, 45, 45)
BG_COLOR_CSS = "#2d2d2d"
BG_COLOR_WEBVIEW = "FF2D2D2D"

# Свёрнутое окно усыпляет WebView2: ExecuteScriptAsync в этом состоянии не
# завершается, поэтому каждый вызов ограничиваем таймаутом.
JS_TIMEOUT = 5.0
# После стольких таймаутов подряд считаем мост мёртвым до восстановления окна.
JS_MAX_FAILURES = 3


def crop_svg(svg_text: str, crop: float = 50) -> str:
    """Обрезает SVG на `crop` пикселей с каждой стороны через viewBox."""
    vb_match = re.search(r'viewBox\s*=\s*["\']([^"\']+)["\']', svg_text)
    if vb_match:
        parts = re.split(r"[\s,]+", vb_match.group(1).strip())
        x, y, w, h = (float(p) for p in parts[:4])
        new_vb = f"{x + crop} {y + crop} {w - 2 * crop} {h - 2 * crop}"
        svg_text = svg_text[: vb_match.start(1)] + new_vb + svg_text[vb_match.end(1) :]
    else:
        w_match = re.search(r'\bwidth\s*=\s*["\']([\d.]+)', svg_text)
        h_match = re.search(r'\bheight\s*=\s*["\']([\d.]+)', svg_text)
        if w_match and h_match:
            w, h = float(w_match.group(1)), float(h_match.group(1))
            new_vb = f"{crop} {crop} {w - 2 * crop} {h - 2 * crop}"
            svg_text = re.sub(r"(<svg\b)", rf'\1 viewBox="{new_vb}"', svg_text, count=1)

    def fix_root(match: re.Match) -> str:
        tag = match.group(0)
        tag = re.sub(r'\s+width\s*=\s*["\'][^"\']*["\']', "", tag, count=1)
        tag = re.sub(r'\s+height\s*=\s*["\'][^"\']*["\']', "", tag, count=1)
        if "preserveAspectRatio" not in tag:
            tag = re.sub(r"(<svg\b)", r'\1 preserveAspectRatio="xMidYMid meet"', tag, count=1)
        return tag

    return re.sub(r"<svg\b[^>]*>", fix_root, svg_text, count=1)


class LoadingWindow:
    def __init__(self, app, on_complete):
        self.app = app
        self.on_complete = on_complete
        self._window_shown = False
        # Отдельный флаг от _window_shown: окно может быть уже показано, но
        # свёрнуто или скрыто. Пока оно не видно, WebView2 не выполняет JS.
        self._window_visible = False
        self._dom_check_started = False
        self._progress = 0
        self._status = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        # WebView2 может «залипнуть» на одном вызове (например, если окно
        # свернули ровно в этот момент). После серии таймаутов перестаём
        # дёргать JS до восстановления окна, иначе UI-поток встанет намертво.
        self._js_failures = 0

        # Конфиг создаётся в App.startup: при фоновом старте загрузочного
        # окна нет, а конфиг нужен всем.
        if getattr(self.app, "config", None) is None:
            self.app.config = Config()
        self._apply_config()

        os.environ["WEBVIEW2_DEFAULT_BACKGROUND_COLOR"] = BG_COLOR_WEBVIEW

        window_size = (300, 400)
        self.window = toga.Window(
            title="Loading",
            size=window_size,
            resizable=False,
            on_show=self._on_window_show,
            on_hide=self._on_window_hide,
        )
        # На GTK окно ещё не realized → get_window() is None → screen_position падает.
        self._center_window(self.window, window_size, app)
        try:
            self.window.hide()
        except Exception as exc:
            logger.debug("__init__: %s", exc)
        self._apply_dark_titlebar()
        self._apply_native_backcolor(getattr(self.window, "_impl", None) and self.window._impl.native)

        self.webview = toga.WebView(
            style=Pack(flex=1),
            on_webview_load=self.on_webview_loaded,
        )

        main_box = toga.Box(
            children=[self.webview],
            style=Pack(direction=COLUMN, background_color=rgb(*BG_COLOR), flex=1),
        )
        self._apply_native_backcolor(main_box._impl.native)
        self.window.content = main_box
        self.load_svg_animation()

    @staticmethod
    def _center_window(window, window_size, app) -> None:
        """Центрирует окно. На GTK до realize screen_position может кидать TypeError."""
        try:
            screens = getattr(app, "screens", None) or []
            if not screens:
                return
            screen = screens[0]
            pos = (
                (screen.size.width - window_size[0]) // 2,
                (screen.size.height - window_size[1]) // 2,
            )
            window.screen_position = pos
        except Exception as exc:
            logger.debug("center window skipped: %s", exc)
            try:
                # фолбэк: абсолютная позиция (может проигнорироваться до show)
                window.position = (
                    max(0, (1920 - window_size[0]) // 2),
                    max(0, (1080 - window_size[1]) // 2),
                )
            except Exception as exc:
                logger.debug("_center_window: %s", exc)

    def _apply_config(self) -> None:
        """Применяет значения из конфигурации к поведению приложения."""
        mode = self.app.config.mode
        logger.info("Режим работы из конфига: %s", mode)
        # TODO: применить mode к ядру (настройка TUN/прокси/обоих).
        # Пока просто фиксируем — в следующих commit'ах тут будет вызов ядра.

    def _apply_dark_titlebar(self):
        if sys.platform != "win32":
            return
        try:
            hwnd = self.window._impl.native.Handle.ToInt32()
            dwm = ctypes.windll.dwmapi
            value = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        except Exception as exc:
            logger.warning("Не удалось применить тёмный заголовок: %s", exc)

    @staticmethod
    def _apply_native_backcolor(native):
        if sys.platform != "win32" or native is None:
            return
        # Импорт clr откладывается до момента вызова: на импорте модуля он
        # загрузил бы pythonnet с дефолтным .NET Framework и лишил Toga
        # возможности выбрать .NET Core (это ломало загрузку coreclr).
        try:
            from System.Drawing import Color  # type: ignore

            native.BackColor = Color.FromArgb(*BG_COLOR)
        except Exception as exc:
            logger.debug("BackColor не применился: %s", exc)

    def on_webview_loaded(self, widget, **kwargs):
        if not self._dom_check_started:
            self._dom_check_started = True
            # Используем asyncio.create_task вместо self.app.loop.create_task
            asyncio.create_task(self._wait_for_dom_and_show())

    # ── Видимость окна ─────────────────────────────────────────────────
    def _on_window_show(self, widget, **kwargs) -> None:
        """Окно развернули/показали — досылаем накопленный прогресс."""
        self._window_visible = True
        # После восстановления окна даём мосту ещё один шанс.
        self._js_failures = 0
        if not self._window_shown:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._refresh_ui())
            )
        except Exception as exc:
            logger.debug("on_show refresh: %s", exc)

    def _on_window_hide(self, widget, **kwargs) -> None:
        """Окно свернули/скрыли — WebView2 перестаёт выполнять JS."""
        self._window_visible = False

    async def _refresh_ui(self) -> None:
        await self._apply_progress()
        await self._apply_status()

    async def _wait_for_dom_and_show(self, timeout: float = 5.0):
        self._loop = asyncio.get_running_loop()
        elapsed = 0.0
        step = 0.25
        while elapsed < timeout:
            try:
                ready = await asyncio.wait_for(
                    self.webview.evaluate_javascript(
                        "document.body.dataset.svgReady === 'true'"
                    ),
                    JS_TIMEOUT,
                )
                if ready:
                    break
            except (RuntimeError, ValueError, asyncio.TimeoutError) as exc:
                logger.debug("WebView DOM is not ready yet: %s", exc)
            await asyncio.sleep(step)
            elapsed += step

        if not self._window_shown:
            self._window_shown = True
            self._window_visible = True
            self.window.show()
            await self._apply_progress()
            await self._apply_status()
        if self.on_complete:
            self.on_complete()

    # ── Планирование JS-вызовов из любого потока ───────────────────────
    def _schedule_js(self, js: str) -> None:
        if not self._window_visible:
            # Свёрнутое окно усыпляет WebView2: вызовы копятся и не завершаются.
            # Актуальное состояние дошлется при восстановлении окна.
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._eval_js(js))
            )
        except Exception as exc:
            logger.debug("schedule_js failed: %s", exc)

    async def _eval_js(self, js: str) -> None:
        if not self._webview_usable():
            return
        try:
            # выражение с return — надёжнее на WebKitGTK, чем «голый» statement
            wrapped = "(function(){" + js + "; return true;})()"
            # ExecuteScriptAsync на свёрнутом/приостановленном WebView2 может
            # не завершиться никогда — без таймаута это намертво вешает
            # вызывающую корутину (и весь этап загрузки вместе с ней).
            await asyncio.wait_for(
                self.webview.evaluate_javascript(wrapped), JS_TIMEOUT
            )
            self._js_failures = 0
        except asyncio.TimeoutError:
            self._js_failures += 1
            if self._js_failures >= JS_MAX_FAILURES:
                logger.warning(
                    "JS-мост загрузочного окна отключён после %d таймаутов",
                    self._js_failures,
                )
        except Exception as exc:
            logger.debug("JS eval failed: %s", exc)

    def _webview_usable(self) -> bool:
        """Можно ли сейчас безопасно дёргать WebView2.

        ExecuteScriptAsync — синхронный COM-вызов в UI-потоке. Пока окно
        свёрнуто, WebView2 приостановлен, и вызов блокирует UI-поток: окно
        перестаёт отвечать и не разворачивается. Поэтому проверяем и наш
        флаг, и живое состояние нативного окна (on_hide мог не сработать).
        """
        if not self._window_visible or self._js_failures >= JS_MAX_FAILURES:
            return False
        try:
            if self.window.state == WindowState.MINIMIZED:
                return False
        except Exception as exc:
            logger.debug("webview_usable: %s", exc)
        return True

    def _set_title(self, text: str) -> None:
        """Меняет заголовок окна. Вызывать только из UI-потока."""
        try:
            self.window.title = text
        except Exception as exc:
            logger.debug("set_title: %s", exc)

    def _schedule_title(self, text: str) -> None:
        """Заголовок из любого потока — через event loop (он же UI-поток).

        WinForms не переносит обращение к контролам из чужих потоков: в .NET
        Core это либо исключение, либо блокирующий SendMessage, из-за которого
        окно выглядит зависшим.
        """
        loop = self._loop
        if loop is None or not loop.is_running():
            # До старта цикла (инициализация окна) мы и так в UI-потоке.
            self._set_title(text)
            return
        try:
            loop.call_soon_threadsafe(self._set_title, text)
        except Exception as exc:
            logger.debug("schedule_title failed: %s", exc)

    # ── Публичное API для прогресса/статуса ────────────────────────────
    def set_progress(self, value: int) -> None:
        """Запоминает прогресс и обновляет индикатор (потокобезопасно)."""
        self._progress = max(0, min(100, int(value)))
        if self._window_visible:
            self._schedule_js(
                f"if(window.setProgress) window.setProgress({self._progress})"
            )

    def set_status(self, text: str) -> None:
        """Обновляет подпись под прогресс-баром (потокобезопасно)."""
        self._status = text or ""
        # WebKitGTK иногда не применяет DOM-подпись — дублируем в title окна
        self._schedule_title(self._status[:80] if self._status else "Loading")
        if self._window_visible:
            self._schedule_js(
                "if(window.setStatus) window.setStatus("
                + json.dumps(self._status, ensure_ascii=False) + ")"
            )

    async def _apply_progress(self) -> None:
        try:
            await self._eval_js(
                f"if(window.setProgress) window.setProgress({self._progress})"
            )
        except Exception as exc:
            logger.debug("Не удалось обновить прогресс загрузки: %s", exc)

    async def _apply_status(self) -> None:
        try:
            try:
                self.window.title = (self._status[:80] if self._status else "Loading")
            except Exception as exc:
                logger.debug("_apply_status: %s", exc)
            await self._eval_js(
                "if(window.setStatus) window.setStatus("
                + json.dumps(self._status or "", ensure_ascii=False) + ")"
            )
        except Exception as exc:
            logger.debug("Не удалось обновить статус загрузки: %s", exc)

    # ── Этапы загрузки ─────────────────────────────────────────────────
    async def run_download_stages(self) -> None:
        """Скачивает Xray, Wintun, geoip, geosite с прогрессом и подписями."""
        bin_dir = app_paths.bin_dir()
        geo_dir = app_paths.geo_dir()

        async def run_stage(
            start: int,
            end: int,
            text: str,
            work,  # callable(progress_cb) -> result, выполнится в отдельном потоке
        ) -> None:
            logger.info("Этап: %s (%d%%–%d%%)", text, start, end)
            self._status = text
            self._progress = start
            # сразу ждём отрисовку (не только fire-and-forget schedule)
            await self._apply_status()
            await self._apply_progress()
            await asyncio.sleep(0.08)

            def stage_cb(downloaded: int, total: int) -> None:
                if total <= 0:
                    # Размер неизвестен — просто покажем, что работаем.
                    return
                frac = min(1.0, max(0.0, downloaded / total))
                pct = int(start + (end - start) * frac)
                self.set_progress(pct)

            def worker():
                return work(stage_cb)

            try:
                await asyncio.to_thread(worker)
            except Exception as exc:
                logger.error("Этап '%s' упал: %s", text, exc, exc_info=True)
                raise
            self.set_progress(end)

        # ── Этап проверки обновлений (0–5%) ──────────────────────────
        try:
            await self._check_update_stage()
        except Exception as exc:
            logger.error("Этап проверки обновлений упал: %s", exc, exc_info=True)

        # ── .NET Desktop Runtime (для WinForms/Toga) ─────────────────
        try:
            await self._ensure_dotnet_stage()
        except Exception as exc:
            logger.error("Этап проверки .NET упал: %s", exc, exc_info=True)

        try:
            await run_stage(
                0, 40,
                "Скачиваю Xray core",
                lambda cb: self._download_selected_core(bin_dir, cb),
            )
        except Exception as exc:  # noqa: BLE001
            self.set_status(f"Не удалось скачать Xray core: {exc}")

        # Wintun нужен только на Windows (TUN-драйвер).
        if sys.platform == "win32":
            try:
                await run_stage(
                    40, 55,
                    "Скачиваю Wintun",
                    lambda cb: download_wintun(bin_dir, progress_cb=cb),
                )
            except Exception as exc:
                self.set_status(f"Не удалось скачать Wintun: {exc}")
        else:
            self.set_progress(55)

        try:
            await run_stage(
                55, 75,
                "Скачиваю geoip.dat",
                lambda cb: download_geofile(
                    GEOIP_URL, geo_dir / "geoip.dat", "geoip.dat", cb,
                ),
            )
        except Exception as exc:
            self.set_status(f"Не удалось скачать geoip.dat: {exc}")

        try:
            await run_stage(
                75, 95,
                "Скачиваю geosite.dat",
                lambda cb: download_geofile(
                    GEOSITE_URL, geo_dir / "geosite.dat", "geosite.dat", cb,
                ),
            )
        except Exception as exc:
            self.set_status(f"Не удалось скачать geosite.dat: {exc}")

        self.set_status("Подготовка завершена")
        self.set_progress(95)

    def _download_selected_core(self, bin_dir: Path, progress_cb) -> Path:
        """Скачивает ядро выбранной версии (или дефолтной при первом запуске)."""
        from net_utils import download_xray_version, xray_binary_name

        selected = self.app.config.get("xray_version")
        exe_path = bin_dir / xray_binary_name()
        if not selected:
            return download_xray(bin_dir, progress_cb=progress_cb)

        cores_dir = bin_dir / "cores"
        cached = download_xray_version(
            selected, cores_dir, progress_cb=progress_cb
        )
        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached, exe_path)
        return exe_path

    async def _ensure_dotnet_stage(self) -> None:
        """Предлагает установить .NET Desktop Runtime, если его нет.

        Без .NET Core 10 Toga откатывается на .NET Framework 4.x, и UI иногда
        перестаёт обрабатывать ввод. Спрашиваем пользователя и, если он не
        против, ставим официальный Windows Desktop Runtime автоматически.
        """
        if sys.platform != "win32":
            return

        import dotnet_runtime

        if dotnet_runtime.is_installed():
            logger.info("dotnet: Windows Desktop Runtime уже установлен")
            # Runtime может быть установлен, но текущий процесс всё равно
            # стартовал на .NET Framework (например, его поставили только что).
            # Тогда нужен перезапуск — CLR уже не переключить.
            if dotnet_runtime.restart_required():
                self.set_status("Перезапуск для применения .NET Desktop Runtime...")
                await self._apply_status()
                await asyncio.sleep(0.5)
                await asyncio.to_thread(dotnet_runtime.restart_app)
            return

        major = dotnet_runtime.required_major()
        self.set_status(f"Требуется .NET Desktop Runtime {major}")
        await self._apply_status()

        agreed = await asyncio.to_thread(dotnet_runtime.confirm_install, major)
        if not agreed:
            logger.info("dotnet: пользователь отказался от установки")
            self.set_status("Работаю без .NET Desktop Runtime")
            await self._apply_status()
            return

        self.set_status(f"Скачиваю .NET Desktop Runtime {major}...")
        await self._apply_status()

        def status_cb(text: str) -> None:
            self.set_status(text)

        def progress_cb(done: int, total: int) -> None:
            # Полоса прогресса принадлежит этапам загрузки бинарников:
            # здесь только лог, чтобы индикатор не прыгал назад.
            if total > 0:
                pct = int(min(1.0, max(0.0, done / total)) * 100)
                if pct and pct % 20 == 0:
                    logger.info("dotnet: загрузка %d%%", pct)

        await asyncio.to_thread(
            dotnet_runtime.ensure_runtime,
            progress_cb,
            status_cb,
        )

        # CLR выбирается при импорте toga_winforms: чтобы приложение реально
        # перешло на .NET Core, нужен перезапуск.
        if dotnet_runtime.restart_required():
            self.set_status("Перезапуск для применения .NET Desktop Runtime...")
            await self._apply_status()
            await asyncio.sleep(0.5)
            await asyncio.to_thread(dotnet_runtime.restart_app)

        if dotnet_runtime.is_installed():
            self.set_status(".NET Desktop Runtime готов")
        else:
            self.set_status("Работаю без .NET Desktop Runtime")
        await self._apply_status()

    async def _check_update_stage(self) -> None:
        """Проверяет обновления и при необходимости запускает установщик."""
        self._status = "Проверяю обновления..."
        self._progress = 0
        await self._apply_status()
        await self._apply_progress()

        auto_update_enabled = self.app.config.get("auto_update_enabled", True)
        logger.info("Автообновления включены: %s", auto_update_enabled)

        if not auto_update_enabled:
            # Проверяем всё равно, чтобы показать уведомление о новой версии
            update_info = check_for_update(APP_VERSION)
            if update_info and not update_info.get("no_installer_for_platform"):
                self.set_status(
                    f"Доступна новая версия v{update_info['version']} "
                    "(автообновления выключены)"
                )
                await self._apply_status()
            elif update_info and update_info.get("no_installer_for_platform"):
                self.set_status(
                    f"Новая версия v{update_info['version']}, "
                    "но нет установщика для вашей платформы"
                )
                await self._apply_status()
            return

        update_info = check_for_update(APP_VERSION)
        if not update_info:
            self.set_progress(5)
            return

        if update_info.get("no_installer_for_platform"):
            self.set_status(
                f"Новая версия v{update_info['version']}, "
                "но нет установщика для вашей платформы"
            )
            await self._apply_status()
            self.set_progress(5)
            return

        download_url = update_info.get("download_url")
        if not download_url:
            self.set_status("Не удалось получить URL установщика")
            await self._apply_status()
            self.set_progress(5)
            return

        # Скачиваем установщик
        self.set_status(f"Скачиваю обновление v{update_info['version']}...")
        await self._apply_status()

        try:
            installer_path = await asyncio.to_thread(
                download_installer,
                download_url,
                get_downloads_folder(),
            )
        except Exception as exc:
            logger.error("Не удалось скачать установщик: %s", exc)
            self.set_status(f"Ошибка скачивания обновления: {exc}")
            await self._apply_status()
            self.set_progress(5)
            return

        # Запускаем установщик в тихом режиме и завершаем клиент
        self.set_status("Запускаю установщик... клиент будет перезапущен")
        await self._apply_status()

        try:
            await asyncio.to_thread(
                run_installer_silent,
                installer_path,
                app_paths.APP_DIR,
            )
        except Exception as exc:
            logger.error("Не удалось запустить установщик: %s", exc)
            self.set_status(f"Ошибка запуска установщика: {exc}")
            await self._apply_status()
            self.set_progress(5)
            return

        # Клиент должен завершиться — установщик сам перезапустит его.
        # sys.exit() внутри задачи asyncio только роняет саму задачу,
        # приложение продолжает жить и держит файлы установки.
        logger.info("Установщик запущен, завершаю клиент")
        self.set_status("Установщик запущен. Завершаю клиент...")
        await self._apply_status()

        # Даем установщику время запуститься перед выходом
        await asyncio.sleep(1.0)
        self._quit_app()

    def _quit_app(self) -> None:
        """Останавливает Xray и закрывает приложение по-настоящему."""
        wrapper = getattr(self.app, "_main_window_wrapper", None)
        if wrapper is not None:
            try:
                wrapper.prepare_for_exit()
            except Exception as exc:
                logger.debug("prepare_for_exit: %s", exc)

        # Страховка: если цикл событий не закроется сам, установщик всё равно
        # должен получить свободные файлы.
        threading.Timer(5.0, lambda: os._exit(0)).start()

        try:
            self.app.exit()
        except Exception as exc:
            logger.warning("app.exit() не сработал: %s", exc)
            os._exit(0)

    def load_svg_animation(self):
        self.webview.set_content(
            "about:blank", build_loading_html(app_paths.assets_dir())
        )


def build_loading_html(assets_dir: Path) -> str:
    """HTML загрузочного экрана. Используется и LoadingWindow, и Android-окном."""
    svg_path = Path(assets_dir) / "startup-animation500x500.svg"
    try:
        raw_svg = svg_path.read_text(encoding="utf-8")
    except OSError:
        # Фолбэк, если ассета нет
        raw_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200">'
            '<circle cx="100" cy="100" r="80" fill="#6c5ce7" />'
            '<text x="100" y="110" fill="#ffffff" text-anchor="middle" '
            'font-family="sans-serif" font-size="20">Loading...</text></svg>'
        )

    svg = crop_svg(raw_svg, crop=50)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  html, body {{
    margin: 0; padding: 0; height: 100%; width: 100%;
    background: {BG_COLOR_CSS}; overflow: hidden; font-family: sans-serif;
  }}
  body {{ display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; }}
  .stage {{ flex: 1; width: 100%; display: flex; align-items: center; justify-content: center; overflow: hidden; visibility: hidden; }}
  .stage > svg {{ max-width: 100%; max-height: 100%; width: auto; height: auto; display: block; }}
  .progress-container {{
      width: 60%; max-width: 200px; height: 6px; background: #3a3a3a;
      border-radius: 3px; margin: 0 0 10px 0; overflow: hidden;
  }}
  .progress-bar {{ width: 0%; height: 100%; background: #6c5ce7; border-radius: 3px; transition: width 0.25s linear; }}
  .status-text {{
      font-size: 13px; color: #d0d0d0; min-height: 18px;
      max-width: 92%; text-align: center; padding: 4px 12px 20px 12px;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      letter-spacing: 0.2px;
      flex-shrink: 0;
  }}
</style>
</head>
<body>
  <div class="stage" id="stage">{svg}</div>
  <div class="progress-container">
      <div class="progress-bar" id="progressBar"></div>
  </div>
  <div class="status-text" id="statusText"></div>
  <script>
    window.addEventListener('load', function() {{
      var stage = document.getElementById('stage');
      var svg = stage.querySelector('svg');
      if (svg && typeof svg.pauseAnimations === 'function') {{ svg.pauseAnimations(); }}
      stage.style.visibility = 'visible';
      if (svg && typeof svg.unpauseAnimations === 'function') {{ svg.unpauseAnimations(); }}
      document.body.dataset.svgReady = 'true';
    }});

    window.setProgress = function(value) {{
      var progress = Math.max(0, Math.min(100, value));
      document.getElementById('progressBar').style.width = progress + '%';
    }};

    window.setStatus = function(text) {{
      var el = document.getElementById('statusText');
      if (el) el.textContent = text || '';
    }};
  </script>
</body>
</html>"""
