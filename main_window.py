import asyncio
import base64
import ctypes
import hashlib
import json
import logging
import re
import shutil
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import toga
from toga.colors import rgb
from toga.handlers import WeakrefCallable
from toga.style import Pack

import app_paths
import android_back
import android_shake
import android_vpn
import debug_server
import iface_io
import notification_design
from config import VALID_MODES
from network_diagnostics import disable_interface, kill_process, run_diagnostics
from network_watcher import NetworkEvent, NetworkState, NetworkWatcher, _probe_network
from net_utils import is_admin, local_ipv4
from platform_info import (
    get_platform,
    is_mobile,
    supports_autostart,
    supports_core_switch,
    supports_system_tray,
    supports_tun,
)
from platform_tray import TrayCallbacks, create_tray
from version import __version__ as APP_VERSION
from xray_manager import RUNTIME_CONFIG_DUMP, XrayManager

logger = logging.getLogger(__name__)

BG_COLOR = (45, 45, 45)
TRAY_MIN_WIDTH = 480
TRAY_MIN_HEIGHT = 560
TRAY_DEFAULT_SIZE = (800, 600)
SUBSCRIPTION_USER_AGENT = "obxod-box/1.0"
DEFAULT_PING_URL = "https://www.gstatic.com/generate_204"

_Color = None
_MouseButtons = None
_SysAction = None
_WINFORMS_OK = False
_DockStyle = None
_FormWindowState = None

if sys.platform == "win32":
    try:
        import clr  # type: ignore

        clr.AddReference("System.Drawing")
        clr.AddReference("System.Windows.Forms")
        import System  # type: ignore
        from System.Drawing import Color as _Color  # type: ignore
        from System.Windows.Forms import (  # type: ignore
            DockStyle as _DockStyle,
            FormWindowState as _FormWindowState,
            MouseButtons as _MouseButtons,
        )
        _SysAction = System.Action
        _WINFORMS_OK = True
    except Exception as _e:
        logging.getLogger(__name__).warning(
            "WinForms/pythonnet недоступны — трей отключён: %s", _e
        )


def _window_state_normal():
    """FormWindowState.Normal.

    pythonnet 3.x не конвертирует int в enum неявно: `WindowState = 0`
    бросает TypeError, и присваивание молча не применяется.
    """
    return _FormWindowState.Normal if _FormWindowState is not None else 0


def _dock_fill():
    """DockStyle.Fill — по той же причине, что и _window_state_normal()."""
    return _DockStyle.Fill if _DockStyle is not None else 5


# ── HTML верстка: assets/main_ui.html + модуль куба ────────────────
# WebView грузится через set_content(about:blank, html), поэтому внешние
# <script src> / <link href> не работают. Собираем инлайн при чтении.
_UI_HTML_CACHE: str | None = None

# Порядок: core css → accent css → cube.js → registry → animation modules.
_CUBE_ASSETS: tuple[tuple[str, str], ...] = (
    ("style", "cube/cube.css"),
    ("style", "cube/animations/accents.css"),
    ("style", "cube/animations/connecting.css"),
    ("style", "cube/animations/network_down.css"),
    ("style", "onboarding.css"),
    ("style", "star_prompt.css"),
    ("style", "access_prompt.css"),
    ("script", "cube/cube.js"),
    ("script", "cube/animations/registry.js"),
    ("script", "cube/animations/connecting.js"),
    ("script", "cube/animations/network_down.js"),
    ("script", "onboarding.js"),
    ("script", "star_prompt.js"),
    ("script", "access_prompt.js"),
    ("script", "flags.js"),
)


def _read_asset(assets_dir: Path, rel: str) -> str:
    path = assets_dir / rel
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("UI asset missing %s: %s", path, e)
        return f"/* missing {rel} */\n" if rel.endswith(".css") else f"console.warn('missing {rel}');\n"


def _assemble_cube_inject(assets_dir: Path) -> tuple[str, str]:
    """Возвращает (css_block, js_block) для вставки в HTML."""
    css_parts: list[str] = []
    js_parts: list[str] = []
    for kind, rel in _CUBE_ASSETS:
        body = _read_asset(assets_dir, rel)
        if kind == "style":
            css_parts.append(f"/* --- {rel} --- */\n{body}")
        else:
            js_parts.append(f"/* --- {rel} --- */\n{body}")
    css_block = "<style>\n" + "\n".join(css_parts) + "\n</style>\n"
    js_block = (
        "<script>\n"
        + "\n".join(js_parts)
        + "\n"
        # авто-mount после DOM; setXrayStatus / setWindowVisible — мост для Python
        + "document.addEventListener('DOMContentLoaded', function () {\n"
        + "  if (window.ObxodCube) {\n"
        + "    window.ObxodCube.mount({\n"
        + "      root: document.getElementById('cube-root'),\n"
        + "      statusDot: document.getElementById('xrayDot'),\n"
        + "      statusText: document.getElementById('xrayText')\n"
        + "    });\n"
        + "  }\n"
        + "});\n"
        + "window.setXrayStatus = function (status, message) {\n"
        + "  if (window.ObxodCube) window.ObxodCube.setStatus(status, message);\n"
        + "};\n"
        + "window.setWindowVisible = function (visible) {\n"
        + "  if (window.ObxodCube) window.ObxodCube.setWindowVisible(visible);\n"
        + "};\n"
        + "</script>\n"
    )
    return css_block, js_block


def _load_ui_html() -> str:
    """Читает main_ui.html, вшивает модуль куба. Кэширует."""
    global _UI_HTML_CACHE
    if _UI_HTML_CACHE is not None:
        return _UI_HTML_CACHE

    assets_dir = app_paths.assets_dir()
    path = assets_dir / "main_ui.html"
    try:
        html = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error("Не читается %s: %s", path, e)
        _UI_HTML_CACHE = (
            "<!DOCTYPE html><html><body style='background:#2d2d2d;color:#fff;"
            "font-family:sans-serif;padding:24px'>UI не найден: "
            f"{path}</body></html>"
        )
        return _UI_HTML_CACHE

    css_block, js_block = _assemble_cube_inject(assets_dir)

    # CSS куба — перед </head>; JS — перед </body>
    if "</head>" in html:
        html = html.replace("</head>", css_block + "</head>", 1)
    else:
        html = css_block + html

    if "</body>" in html:
        html = html.replace("</body>", js_block + "</body>", 1)
    else:
        html = html + js_block

    _UI_HTML_CACHE = html
    return _UI_HTML_CACHE


def _sanitize_provider_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    name = name[:80].strip(" .")
    return name or f"provider_{int(time.time())}"


def _config_id(kind: str, raw) -> str:
    if kind == "xray" and isinstance(raw, dict):
        payload = json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")
    else:
        payload = str(raw).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


class MainWindow:
    def __init__(self, app, on_ready=None, start_hidden: bool = False,
                 show_loading: bool = False):
        self.app = app
        self.on_ready = on_ready
        self.start_hidden = start_hidden
        # Android: единственное окно сначала показывает загрузочный экран,
        # затем подменяет содержимое основным UI (второе окно невозможно).
        # На мобильных первый кадр рисует нативный splash, поэтому
        # загрузочный экран показываем только после ответа WebView.
        self._mobile_splash_phase = bool(show_loading) and is_mobile()
        self._loading_phase = bool(show_loading) and not is_mobile()
        self._pending_main_ui = False
        self._core_error: str | None = None
        self._ready_notified = False
        self._web_message_handler_installed = False
        self.config = app.config

        self._loaded_configs: list[dict] = []
        self._import_lock = asyncio.Lock()
        self._toggle_lock = asyncio.Lock()
        # Единый лок для всех операций с VPN-сервисом и ядром на Android:
        # тоггл, уведомления и сетевые события не должны гоняться.
        self._vpn_lock = asyncio.Lock()
        self._ping_lock = asyncio.Lock()
        self._restart_lock = asyncio.Lock()
        self._diagnostics_lock = asyncio.Lock()
        self._ping_generation = 0
        self._diagnostics_generation = 0
        self._last_diagnostics: dict = {}
        self._vpn_notify_task: asyncio.Task | None = None
        self._settings_open = False
        self._settings_tab = ""
        self._debug_server: debug_server.DebugServer | None = None
        self._debug_pending: dict[str, dict] = {}
        self._debug_grants: list[dict] = []
        self._debug_sessions: list[dict] = []
        self._debug_session_pending: dict[str, dict] = {}
        android_back.set_handler(self._handle_back)
        self._shake_detector: android_shake.ShakeDetector | None = None
        self._diagnostics_pids: dict[int, str] = {}

        self._is_resizing: bool = False
        self._resize_timer: threading.Timer | None = None
        self._js_failures: int = 0
        self._saved_normal_size: tuple[int, int] = (800, 600)
        self._was_minimized: bool = False

        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._last_js_visible: bool | None = None

        self._tray = None
        self._tray_menu = None
        self._tray_installed: bool = False
        self._tray_backend = None
        self._user_requested_exit: bool = False
        self._is_hidden_to_tray: bool = False
        self._handling_minimize: bool = False
        self._saved_bounds: tuple[int, int, int, int] | None = None

        self.xray_manager = XrayManager(app)

        self._network_watcher = NetworkWatcher(
            interval=float(self.config.get("network_watch_interval", 2)),
        )
        self._want_xray_running = False
        self._network_ok = True
        self._autoconnect_pending: bool = bool(
            self.config.get("autoconnect_enabled", False)
        )
        self._subscription_task: asyncio.Task | None = None
        self._hidden_bootstrap_task: asyncio.Task | None = None
        self._background_tasks_started: bool = False
        self._autostart_actual: bool | None = None

        self._setting_validators = {
            "xray_loglevel": lambda v: v in ("debug", "info", "warning", "error", "none"),
            "xray_log_rotate_minutes": lambda v: isinstance(v, int) and 1 <= v <= 1440,
            "xray_log_enabled": lambda v: isinstance(v, bool),
            "runtime_config_dump_enabled": lambda v: isinstance(v, bool),
            "network_watch_enabled": lambda v: isinstance(v, bool),
            "network_watch_interval": lambda v: isinstance(v, (int, float)) and 1 <= v <= 60,
            "network_auto_reconnect": lambda v: isinstance(v, bool),
            "network_restart_on_iface_change": lambda v: isinstance(v, bool),
            "ping_url": lambda v: isinstance(v, str) and v.lower().startswith(("http://", "https://")) and len(v) < 2048,
            "ping_timeout": lambda v: isinstance(v, int) and 1 <= v <= 30,
            "ping_concurrency": lambda v: isinstance(v, int) and 1 <= v <= 20,
            "ping_method": lambda v: v in ("http", "tcp", "icmp"),
            "ping_measure": lambda v: v in ("response", "handshake"),
            "ping_aggregate": lambda v: v in ("median", "mean", "max"),
            "ping_warmup": lambda v: isinstance(v, bool),
            "ping_warmup_count": lambda v: isinstance(v, int) and 0 <= v <= 20,
            "ping_samples": lambda v: isinstance(v, int) and 1 <= v <= 20,
            "ping_green_ms": lambda v: isinstance(v, (int, float)) and 5 <= v <= 1000,
            "ping_green_jitter_ms": lambda v: isinstance(v, (int, float)) and 5 <= v <= 1000,
            "proxy_auth_enabled": lambda v: isinstance(v, bool),
            "proxy_listen": lambda v: v in ("127.0.0.1", "0.0.0.0"),
            "proxy_username": lambda v: (
                isinstance(v, str)
                and 0 < len(v.strip()) <= 64
                and not any(ord(c) < 32 for c in v)
            ),
            "proxy_password": lambda v: (
                isinstance(v, str)
                and 8 <= len(v) <= 256
                and not any(ord(c) < 32 for c in v)
            ),
            "routing_set": lambda v: v is None or (
                isinstance(v, str)
                and 0 < len(v) <= 100
                and "/" not in v and "\\" not in v and ".." not in v
            ),
            "auto_update_enabled": lambda v: isinstance(v, bool),
            "autostart_enabled": lambda v: isinstance(v, bool),
            "autostart_background": lambda v: isinstance(v, bool),
            "autoconnect_enabled": lambda v: isinstance(v, bool),
            "subscription_auto_update_enabled": lambda v: isinstance(v, bool),
            "ping_on_startup": lambda v: isinstance(v, bool),
            "ping_after_subscription_update": lambda v: isinstance(v, bool),
            "routing_enabled": lambda v: isinstance(v, bool),
            "notification_design": lambda v: (
                isinstance(v, str)
                and 0 < len(v) <= 64
                and "/" not in v and "\\" not in v and ".." not in v
            ),
            "debug_enabled": lambda v: isinstance(v, bool),
            "debug_port": lambda v: isinstance(v, int) and 1024 <= v <= 65535,
        }

        window_size = (800, 600)
        self._saved_normal_size = window_size

        self.window = toga.Window(
            title="Obxod-BOX",
            size=window_size,
            resizable=True,
        )
        # GTK: до realize screen_position падает (get_window() is None)
        try:
            screens = getattr(app, "screens", None) or []
            if screens:
                screen = screens[0]
                self.window.screen_position = (
                    (screen.size.width - window_size[0]) // 2,
                    (screen.size.height - window_size[1]) // 2,
                )
        except Exception as exc:
            logger.debug("main window center skipped: %s", exc)
        try:
            self.window.hide()
        except Exception as exc:
            logger.debug("__init__: %s", exc)
        self._apply_dark_titlebar()
        try:
            self._apply_native_backcolor(self.window._impl.native)
        except Exception as exc:
            logger.debug("__init__: %s", exc)

        self._install_size_guard()
        self.window.on_close = self._toga_on_close
        try:
            self.window.on_show = self._on_window_show
            self.window.on_hide = self._on_window_hide
        except Exception as exc:
            logger.debug("window lifecycle handlers: %s", exc)

        self.webview = toga.WebView(
            style=Pack(flex=1),
            on_webview_load=self._on_webview_load,
            on_navigation_starting=self._on_navigation_starting,
        )
        if self._loading_phase:
            from loading_window import build_loading_html

            self.webview.set_content(
                "about:blank", build_loading_html(app_paths.assets_dir())
            )
        elif self._mobile_splash_phase:
            # Нативный splash уже на экране. Держим WebView пустым того же
            # цвета, чтобы не было вспышки, пока страница просыпается.
            self.webview.set_content(
                "about:blank",
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<style>html,body{margin:0;height:100%;background:#2d2d2d}</style>"
                "</head><body></body></html>",
            )
        else:
            self.webview.set_content("about:blank", self._render_html())

        main_box = toga.Box(
            children=[self.webview],
            style=Pack(background_color=rgb(*BG_COLOR), flex=1),
        )
        self._apply_native_backcolor(main_box._impl.native)
        self.window.content = main_box
        self._configure_mobile_webview()

        if start_hidden:
            # Скрытое окно может не прислать on_webview_load, а автоподключение
            # и пинг при запуске должны отработать. Bootstrap идемпотентен:
            # повторный вызов из on_webview_load ничего не сломает.
            try:
                self._hidden_bootstrap_task = asyncio.create_task(
                    self._bootstrap_when_hidden()
                )
            except RuntimeError:
                self._hidden_bootstrap_task = None

    def _lock_mobile_orientation(self) -> None:
        """Android: запрещаем автоповорот на телефонах.

        При малой высоте и большой ширине верстка ломается, поэтому
        фиксируем портрет. На планшетах (smallestScreenWidthDp >= 600)
        поворот оставляем — там места хватает.
        """
        try:
            from android.content.pm import ActivityInfo
            from org.beeware.android import MainActivity

            activity = MainActivity.singletonThis
            if activity is None:
                return
            config = activity.getResources().getConfiguration()
            if config.smallestScreenWidthDp >= 600:
                logger.info("mobile orientation: планшет, поворот разрешён")
                return
            activity.setRequestedOrientation(
                ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
            )
            logger.info("mobile orientation: портрет зафиксирован")
        except Exception as e:
            logger.debug("mobile orientation lock: %s", e)

    def _configure_mobile_webview(self) -> None:
        """Android: отключаем жесты зума и растягиваем WebView на весь экран.

        Toga включает pinch-zoom по умолчанию, а RelativeLayout контейнера
        растёт под размер контента — из-за этого появляется прокрутка страницы.
        """
        if not is_mobile():
            return
        self._lock_mobile_orientation()
        try:
            impl = self.webview._impl
            settings = getattr(impl, "settings", None)
            if settings is not None:
                settings.setBuiltInZoomControls(False)
                settings.setDisplayZoomControls(False)
                settings.setSupportZoom(False)
                settings.setLoadWithOverviewMode(False)
                settings.setUseWideViewPort(False)
        except Exception as e:
            logger.debug("mobile webview settings: %s", e)
        try:
            from android.view import ViewGroup

            native = self.webview._impl.native
            lp = native.getLayoutParams()
            if lp is not None:
                lp.width = ViewGroup.LayoutParams.MATCH_PARENT
                lp.height = ViewGroup.LayoutParams.MATCH_PARENT
                native.setLayoutParams(lp)
            native.setOverScrollMode(2)  # OVER_SCROLL_NEVER
            native.setVerticalScrollBarEnabled(False)
            native.setHorizontalScrollBarEnabled(False)
            # Тёмный фон WebView: иначе при недогруженной странице
            # просвечивает белое полотно.
            native.setBackgroundColor(0xFF2D2D2D)
        except Exception as e:
            logger.debug("mobile webview layout: %s", e)
        # Контейнер окна растягивает RelativeLayout под размер контента
        # (max(native, layout)) — из-за этого появляется прокрутка страницы.
        try:
            from android.view import ViewGroup

            container = getattr(self.window._impl, "container", None)
            native_content = getattr(container, "native_content", None)
            if native_content is not None:
                lp = native_content.getLayoutParams()
                if lp is not None:
                    lp.width = ViewGroup.LayoutParams.MATCH_PARENT
                    lp.height = ViewGroup.LayoutParams.MATCH_PARENT
                    native_content.setLayoutParams(lp)
        except Exception as e:
            logger.debug("mobile container layout: %s", e)

    async def _bootstrap_when_hidden(self) -> None:
        await asyncio.sleep(3.0)
        if self._ready_notified:
            return
        logger.info("Скрытый старт: WebView не загрузился — запускаю bootstrap")
        try:
            self._main_loop = asyncio.get_running_loop()
            self.xray_manager.bind_loop(self._main_loop)
        except RuntimeError:
            pass
        self._ready_notified = True
        # Окно уже скрыто (window.hide() в __init__), но флаг трея не выставлен.
        # Без него каждый JS-пуш дёргал бы WebView2 у невидимого окна.
        self._ui_deferred(self._hide_to_tray)
        self._start_background_tasks()

    def _start_background_tasks(self) -> None:
        """Bootstrap и поллер статуса — ровно один раз за запуск."""
        if self._background_tasks_started:
            return
        self._background_tasks_started = True
        asyncio.create_task(self._bootstrap())
        asyncio.create_task(self._xray_status_poller())
        self._start_debug_server()
        asyncio.create_task(self._secure_window_loop())
        if is_mobile():
            self._start_shake_detector()

    def _on_window_show(self, *args, **kwargs) -> None:
        if is_mobile():
            self._start_shake_detector()

    def _on_window_hide(self, *args, **kwargs) -> None:
        if is_mobile():
            self._stop_shake_detector()

    def _start_shake_detector(self) -> None:
        if not is_mobile() or self._shake_detector is not None:
            return
        try:
            detector = android_shake.ShakeDetector(self._on_shake)
            if detector.start():
                self._shake_detector = detector
        except Exception as e:
            logger.debug("shake detector start: %s", e)

    def _stop_shake_detector(self) -> None:
        detector = self._shake_detector
        self._shake_detector = None
        if detector is not None:
            try:
                detector.stop()
            except Exception as e:
                logger.debug("shake detector stop: %s", e)

    def _on_shake(self) -> None:
        self._schedule_js(
            "window.obxodDismissWarning && window.obxodDismissWarning();"
        )

    async def _secure_window_loop(self) -> None:
        """FLAG_SECURE только там, где это действительно нужно.

        Защищаем от скриншотов/записи экрана:
        - окно подтверждения доступа/сессии MCP (ввод кода);
        - вкладку «Прокси» в настройках (там видны логин/пароль прокси).
        В остальных местах защита не включается, чтобы приложение можно
        было смотреть и транслировать.
        """
        from platform_info import is_mobile

        if not is_mobile():
            return
        last: bool | None = None
        try:
            while True:
                secure = (
                    bool(self._debug_pending)
                    or bool(self._debug_session_pending)
                    or (self._settings_open and self._settings_tab == "proxy")
                )
                if secure != last:
                    android_vpn.set_secure(secure)
                    last = secure
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------
    # Debug-сервер для MCP-агента
    # ------------------------------------------------------------------
    def _start_debug_server(self) -> None:
        if not self.config.get("debug_enabled", True):
            return
        if self._debug_server is not None and self._debug_server.running:
            return
        port = int(self.config.get("debug_port", debug_server.DEFAULT_PORT))
        self._debug_grants = [
            dict(g) for g in (self.config.get("debug_grants") or [])
            if isinstance(g, dict)
        ]
        self._debug_sessions = [
            dict(s) for s in (self.config.get("debug_sessions") or [])
            if isinstance(s, dict)
        ]
        handlers = debug_server.DebugHandlers(
            status=self._debug_status,
            stats=self._debug_stats,
            logs=self._debug_logs,
            eval_js=self._debug_eval_js,
            dispatch=self._debug_dispatch,
            update_setting=self._debug_update_setting,
            log=self._debug_log,
            request_access=self._debug_request_access,
            validate_access=self._debug_validate_access,
            list_grants=self._debug_list_grants,
            revoke_grant=self._debug_revoke_grant,
            session_request=self._debug_session_request,
            session_wait=self._debug_session_wait,
            files_list=self._debug_files_list,
            files_read=self._debug_files_read,
            files_write=self._debug_files_write,
            files_delete=self._debug_files_delete,
            routing_list=self._debug_routing_list,
            routing_activate=self._debug_routing_activate,
            routing_validate=self._debug_routing_validate,
            routing_decide=self._debug_routing_decide,
            runtime_config=self._debug_runtime_config,
            geo_categories=self._debug_geo_categories,
            settings=self._debug_settings,
            action=self._debug_action,
            probe=self._debug_probe,
            refresh_ui=self._debug_refresh_ui,
            notification_list=self._debug_notification_list,
            notification_get=self._debug_notification_get,
            notification_save=self._debug_notification_save,
            notification_delete=self._debug_notification_delete,
            notification_select=self._debug_notification_select,
            notification_export=self._debug_notification_export,
            notification_import=self._debug_notification_import,
            notification_preview=self._debug_notification_preview,
            notification_stats=self._debug_notification_stats,
            iface_import=self._debug_iface_import,
            iface_export=self._debug_iface_export,
        )
        server = debug_server.DebugServer(port, handlers)
        if server.start():
            self._debug_server = server
            logger.info("Debug-сервер слушает 127.0.0.1:%d", port)
        else:
            logger.warning("Debug-сервер не запущен (порт %d занят?)", port)

    def _stop_debug_server(self) -> None:
        server = self._debug_server
        self._debug_server = None
        if server is not None:
            server.stop()

    def _debug_run_coro(self, coro, timeout: float = 10.0):
        loop = self._main_loop
        if loop is None or not loop.is_running():
            raise RuntimeError("main loop недоступен")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _debug_status(self) -> dict:
        running = self.xray_manager.is_running
        return {
            "platform": get_platform().value,
            "version": APP_VERSION,
            "xray_status": self.xray_manager.status,
            "xray_message": self.xray_manager.status_message,
            "xray_running": bool(running),
            "want_xray_running": bool(self._want_xray_running),
            "network_ok": bool(self._network_ok),
            "network": {
                "iface": self._network_watcher.state.iface,
                "is_up": self._network_watcher.state.is_up,
            },
            "mode": self.config.mode,
            "active_provider": self.config.get("active_provider"),
            "active_config_id": self.config.get("active_config_id"),
            "settings_open": bool(self._settings_open),
            "vpn": {
                "alive": android_vpn.is_alive(),
                "established": android_vpn.is_established(),
                "tun_fd": android_vpn.tun_fd(),
            } if is_mobile() else None,
        }

    def _debug_stats(self) -> dict:
        up, down = self.xray_manager.query_traffic()
        return {
            "traffic": {"up": up, "down": down},
            "diagnostics": self._last_diagnostics,
            "network": {
                "iface": self._network_watcher.state.iface,
                "is_up": self._network_watcher.state.is_up,
            },
        }

    def _debug_logs(self, source: str, lines: int) -> dict:
        lines = max(1, min(2000, int(lines)))
        if source == "xray":
            path = self.xray_manager.log_file
        elif source == "supervisor":
            path = self.xray_manager.supervisor_log_file
        else:
            path = app_paths.logs_dir() / "app.log"
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            return {"source": source, "lines": [], "error": str(e)}
        tail = text.splitlines()[-lines:]
        return {"source": source, "lines": tail, "size": len(text)}

    def _debug_eval_js(self, js: str):
        return self._debug_run_coro(self._eval_js(js), timeout=10.0)

    def _debug_dispatch(self, msg: dict) -> None:
        loop = self._main_loop
        if loop is None or not loop.is_running():
            raise RuntimeError("main loop недоступен")
        loop.call_soon_threadsafe(self._dispatch_web_message, msg)

    def _debug_update_setting(self, key: str, value) -> dict:
        self._debug_run_coro(self._handle_update_setting(key, value), timeout=15.0)
        self._debug_schedule_push_settings()
        return {"ok": True, "key": key, "value": self.config.get(key)}

    # ------------------------------------------------------------------
    # Debug: файлы конфигурации
    # ------------------------------------------------------------------
    _FILES_MAX_BYTES = 512 * 1024

    def _debug_resolve(self, rel: str) -> Path:
        """Путь внутри config_dir; выход за его пределы запрещён."""
        root = app_paths.config_dir().resolve()
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        target = (root / rel).resolve() if rel else root
        if target != root and root not in target.parents:
            raise ValueError("path вне каталога конфигурации")
        return target

    def _debug_files_list(self, rel: str) -> dict:
        target = self._debug_resolve(rel)
        if not target.exists():
            raise FileNotFoundError(f"нет такого пути: {rel}")
        root = app_paths.config_dir().resolve()
        entries = []
        if target.is_dir():
            for item in sorted(target.iterdir()):
                try:
                    stat = item.stat()
                except OSError:
                    continue
                entries.append({
                    "path": str(item.relative_to(root)).replace("\\", "/"),
                    "name": item.name,
                    "dir": item.is_dir(),
                    "size": stat.st_size if item.is_file() else None,
                    "mtime": int(stat.st_mtime),
                })
        else:
            stat = target.stat()
            entries.append({
                "path": str(target.relative_to(root)).replace("\\", "/"),
                "name": target.name,
                "dir": False,
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
            })
        return {"ok": True, "path": rel, "entries": entries}

    def _debug_files_read(self, rel: str) -> dict:
        target = self._debug_resolve(rel)
        if not target.is_file():
            raise FileNotFoundError(f"нет такого файла: {rel}")
        size = target.stat().st_size
        if size > self._FILES_MAX_BYTES:
            raise ValueError(f"файл больше {self._FILES_MAX_BYTES} байт")
        text = target.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "path": rel, "size": size, "content": text}

    def _debug_files_write(self, rel: str, content: str) -> dict:
        target = self._debug_resolve(rel)
        if target == app_paths.config_dir().resolve():
            raise ValueError("нельзя перезаписать каталог")
        if target.suffix.lower() == ".json":
            try:
                json.loads(content)
            except json.JSONDecodeError as e:
                raise ValueError(f"невалидный JSON: {e}") from e
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        logger.info("MCP: записан файл %s", target)
        return {"ok": True, "path": rel, "size": target.stat().st_size}

    def _debug_files_delete(self, rel: str) -> dict:
        target = self._debug_resolve(rel)
        if not target.is_file():
            raise FileNotFoundError(f"нет такого файла: {rel}")
        target.unlink()
        logger.info("MCP: удалён файл %s", target)
        return {"ok": True, "path": rel, "deleted": True}

    # ------------------------------------------------------------------
    # Debug: маршрутизация
    # ------------------------------------------------------------------
    def _debug_geo(self) -> dict:
        import geo_index

        return geo_index.categories(app_paths.geo_dir() / "geosite.dat")

    def _debug_routing_list(self) -> dict:
        import routing_store

        routing_dir = app_paths.routing_dir()
        geo = self._debug_geo()
        sets = []
        for item in self._list_routing_sets():
            entry = dict(item)
            try:
                preset = routing_store.read_preset(routing_dir, item["name"])
                check = routing_store.validate_preset(preset, geo)
                entry["rules"] = check["rules"]
                entry["valid"] = check["ok"]
                entry["warnings"] = check["warnings"]
                entry["errors"] = check["errors"]
            except routing_store.PresetError as e:
                entry["valid"] = False
                entry["errors"] = [str(e)]
            sets.append(entry)
        return {
            "ok": True,
            "dir": str(routing_dir),
            "active": self.config.get("routing_set"),
            "enabled": bool(self.config.get("routing_enabled", True)),
            "sets": sets,
            "geo_categories": len(geo),
        }

    def _debug_routing_activate(self, name: str) -> dict:
        import routing_store

        routing_dir = app_paths.routing_dir()
        preset = routing_store.read_preset(routing_dir, name)
        check = routing_store.validate_preset(preset, self._debug_geo())
        if not check["ok"]:
            return {"ok": False, "error": "пресет невалиден", **check}

        self.config.set("routing_set", name)
        self.config.set("routing_enabled", True)
        self.config.save()
        logger.info("MCP: активирован пресет %r", name)

        running = self.xray_manager.is_running
        if running:
            self._debug_run_coro(
                self._restart_xray_after_routing_change(), timeout=60.0
            )
        self._debug_run_coro(self._push_routing_sets(), timeout=15.0)
        return {
            "ok": True,
            "active": name,
            "restarted": bool(running),
            "warnings": check["warnings"],
        }

    def _debug_routing_validate(
        self, name: str | None, preset: dict | None
    ) -> dict:
        import routing_store

        if preset is None:
            if not name:
                raise ValueError("нужен name или preset")
            preset = routing_store.read_preset(app_paths.routing_dir(), name)
        result = routing_store.validate_preset(preset, self._debug_geo())
        return {"ok": True, "name": name, **result}

    def _debug_routing_decide(self, domain: str) -> dict:
        import geo_index

        runtime = self._runtime_config_payload()
        rules = (runtime.get("routing") or {}).get("rules") or []
        if not rules:
            return {"ok": False, "error": "runtime-конфиг пуст (ядро не запущено?)"}
        geo = self._debug_geo()
        decision = geo_index.decide(domain, rules, geo)
        return {"ok": True, "domain": domain, "rules_total": len(rules), **decision}

    def _debug_runtime_config(self) -> dict:
        return self._runtime_config_payload()

    def _debug_geo_categories(self, source: str, limit: int, needle: str) -> dict:
        import geo_index

        if source not in ("geosite", "geoip"):
            raise ValueError("file: geosite | geoip")
        path = app_paths.geo_dir() / f"{source}.dat"
        if source == "geoip":
            return {
                "ok": True,
                "file": str(path),
                "exists": path.exists(),
                "size": path.stat().st_size if path.exists() else 0,
                "categories": [],
                "note": "разбор geoip не поддерживается",
            }
        geo = geo_index.categories(path)
        needle = (needle or "").strip().upper()
        names = sorted(geo)
        if needle:
            names = [n for n in names if needle in n]
        limit = max(1, min(2000, int(limit)))
        return {
            "ok": True,
            "file": str(path),
            "exists": path.exists(),
            "size": path.stat().st_size if path.exists() else 0,
            "total": len(geo),
            "matched": len(names),
            "categories": [
                {"name": n, "domains": len(geo[n])} for n in names[:limit]
            ],
        }

    # ------------------------------------------------------------------
    # Debug: настройки, действия, диагностика
    # ------------------------------------------------------------------
    _SECRET_KEYS = ("proxy_password", "debug_grants", "debug_sessions")

    def _debug_settings(self, include_secrets: bool = False) -> dict:
        from config import DEFAULTS

        out = {}
        for key in DEFAULTS:
            if not include_secrets and key in self._SECRET_KEYS:
                continue
            out[key] = self.config.get(key)
        out["proxy_port"] = self.xray_manager.proxy_port
        return out

    def _debug_action(self, action: str, body: dict) -> dict:
        running = self.xray_manager.is_running
        if action == "connect":
            if running:
                return {"ok": True, "action": action, "changed": False,
                        "xray_running": True}
            self._debug_run_coro(
                self._handle_toggle_connection(bool(body.get("force_insecure"))),
                timeout=90.0,
            )
            return {"ok": True, "action": action, "changed": True,
                    "xray_running": self.xray_manager.is_running}
        if action == "disconnect":
            if not running:
                return {"ok": True, "action": action, "changed": False,
                        "xray_running": False}
            self._debug_run_coro(self._handle_toggle_connection(True), timeout=90.0)
            return {"ok": True, "action": action, "changed": True,
                    "xray_running": self.xray_manager.is_running}
        if action == "restart_core":
            record = self._get_active_record()
            if record is None or record["kind"] != "xray":
                return {"ok": False, "error": "нет активного xray-конфига"}
            self._debug_run_coro(
                self._restart_xray_after_routing_change(), timeout=90.0
            )
            return {"ok": True, "action": action,
                    "xray_running": self.xray_manager.is_running}
        if action == "update_geofiles":
            self._debug_run_coro(self._handle_update_geofiles(), timeout=180.0)
            return {"ok": True, "action": action}
        if action == "ping_all":
            self._debug_run_coro(self._handle_ping_all(), timeout=180.0)
            return {"ok": True, "action": action}
        # Остальные действия — те же, что шлёт UI: пробрасываем как web-сообщение.
        self._debug_dispatch(body)
        return {"ok": True, "action": action, "dispatched": True}

    def _debug_probe(self, url: str, via: str = "tun") -> dict:
        """HTTP-запрос с устройства: через туннель (локальный прокси) или напрямую."""
        import time as _time
        import urllib.error
        import urllib.request

        if via not in ("tun", "direct"):
            raise ValueError("via: tun | direct")
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("url должен начинаться с http:// или https://")

        handlers = []
        if via == "tun":
            port = self.xray_manager.proxy_port
            if not self.xray_manager.is_running:
                return {"ok": False, "error": "ядро не запущено — туннеля нет"}
            proxy = f"http://127.0.0.1:{port}"
            if self.config.get("proxy_auth_enabled", True):
                user = self.config.get("proxy_username", "obxod")
                password = self.config.get("proxy_password", "")
                proxy = (
                    f"http://{quote(user)}:"
                    f"{quote(password)}@127.0.0.1:{port}"
                )
            handlers.append(urllib.request.ProxyHandler({
                "http": proxy, "https": proxy,
            }))
        else:
            handlers.append(urllib.request.ProxyHandler({}))

        opener = urllib.request.build_opener(*handlers)
        started = _time.monotonic()
        try:
            with opener.open(url, timeout=20) as resp:
                body = resp.read(4096)
                elapsed = int((_time.monotonic() - started) * 1000)
                return {
                    "ok": True,
                    "via": via,
                    "url": url,
                    "status": resp.status,
                    "elapsed_ms": elapsed,
                    "body": body.decode("utf-8", "replace")[:512],
                }
        except urllib.error.HTTPError as e:
            elapsed = int((_time.monotonic() - started) * 1000)
            return {
                "ok": True,
                "via": via,
                "url": url,
                "status": e.code,
                "elapsed_ms": elapsed,
                "body": e.read(512).decode("utf-8", "replace"),
            }
        except Exception as e:
            elapsed = int((_time.monotonic() - started) * 1000)
            return {
                "ok": False,
                "via": via,
                "url": url,
                "elapsed_ms": elapsed,
                "error": f"{type(e).__name__}: {e}",
            }

    def _debug_refresh_ui(self) -> dict:
        self._debug_run_coro(self._push_settings(), timeout=20.0)
        self._debug_run_coro(self._push_routing_sets(), timeout=20.0)
        return {"ok": True, "refreshed": ["settings", "routing"]}

    # ------------------------------------------------------------------
    # Debug: дизайны уведомления
    # ------------------------------------------------------------------
    def _debug_notification_list(self) -> dict:
        return {
            "ok": True,
            "dir": str(notification_design.designs_dir()),
            "active": notification_design.active_name(self.config),
            "icons": notification_design.ICONS,
            "stats_catalog": notification_design.xray_stats.STATS_CATALOG,
            "designs": notification_design.list_designs(),
        }

    def _debug_notification_get(self, name: str) -> dict:
        design = notification_design.read_design(name)
        return {
            "ok": True,
            "name": design["name"],
            "design": design,
            "preview": notification_design.sample_preview(design),
        }

    def _debug_notification_save(self, name: str, design: dict) -> dict:
        saved = notification_design.save_design(name, design)
        self.config.set("notification_design", saved["name"])
        self.config.save()
        self._debug_run_coro(self._push_settings(), timeout=15.0)
        return {
            "ok": True,
            "name": saved["name"],
            "design": saved,
            "preview": notification_design.sample_preview(saved),
        }

    def _debug_notification_delete(self, name: str) -> dict:
        deleted = notification_design.delete_design(name)
        if self.config.get("notification_design") == name:
            self.config.set("notification_design", notification_design.DEFAULT_NAME)
            self.config.save()
        self._debug_run_coro(self._push_settings(), timeout=15.0)
        return {"ok": True, "name": name, "deleted": bool(deleted)}

    def _debug_notification_select(self, name: str) -> dict:
        safe = notification_design.safe_name(name)
        if not notification_design.design_path(safe).is_file():
            raise FileNotFoundError(f"нет такого дизайна: {name}")
        self.config.set("notification_design", safe)
        self.config.save()
        self._debug_run_coro(self._push_settings(), timeout=15.0)
        return {"ok": True, "active": safe}

    def _debug_notification_export(self, name: str) -> dict:
        design = notification_design.read_design(name)
        return {"ok": True, "name": design["name"], "design": design}

    def _debug_notification_import(self, design: dict) -> dict:
        if not isinstance(design, dict):
            raise ValueError("design должен быть объектом")
        name = str(design.get("name") or "").strip()
        if not name:
            raise ValueError("в дизайне нет поля name")
        saved = notification_design.save_design(name, design)
        self.config.set("notification_design", saved["name"])
        self.config.save()
        self._debug_run_coro(self._push_settings(), timeout=15.0)
        return {
            "ok": True,
            "name": saved["name"],
            "design": saved,
            "preview": notification_design.sample_preview(saved),
        }

    def _debug_notification_preview(self, design: dict | None) -> dict:
        return {
            "ok": True,
            "preview": notification_design.sample_preview(design),
        }

    def _debug_notification_stats(self, design: dict | None) -> dict:
        enabled = notification_design.xray_stats.enabled_ids(
            (design or {}).get("stats")
        )
        return {
            "ok": True,
            "enabled": enabled,
            "values": self.xray_manager.query_stats(enabled),
        }

    def _debug_iface_import(self, content: str | None, path: str | None) -> dict:
        if content is None:
            if not path:
                raise ValueError("нужен content или path")
            content = Path(path).read_text(encoding="utf-8", errors="replace")
        data = json.loads(content)
        if not isinstance(data, dict):
            raise ValueError("ожидается JSON-объект")
        kind = str(data.get("type") or "").strip()
        if kind != "notification":
            raise ValueError("неизвестный тип конфига")
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("в конфиге нет поля name")
        saved = notification_design.save_design(name, data)
        self.config.set("notification_design", saved["name"])
        self.config.save()
        self._debug_run_coro(self._push_settings(), timeout=15.0)
        return {"ok": True, "type": kind, "name": saved["name"], "design": saved}

    def _debug_iface_export(
        self, kind: str, name: str, path: str | None
    ) -> dict:
        if str(kind or "") != "notification":
            raise ValueError("неизвестный тип конфига")
        design = notification_design.read_design(name)
        payload = json.dumps(design, ensure_ascii=False, indent=2) + "\n"
        if path:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload, encoding="utf-8")
            return {
                "ok": True,
                "type": kind,
                "name": design["name"],
                "path": str(target),
                "size": target.stat().st_size,
            }
        return {
            "ok": True,
            "type": kind,
            "name": design["name"],
            "filename": f"notify-design-{design['name']}.json",
            "content": payload,
        }

    def _debug_log(self, message: str) -> None:
        logger.info("MCP: %s", message)

    def _debug_request_access(self, name: str, ttl_minutes: int) -> dict:
        import secrets
        import time

        request_id = secrets.token_hex(4)
        nonce = secrets.token_hex(16)
        event = threading.Event()
        entry = {
            "id": request_id,
            "name": name,
            "ttl_minutes": ttl_minutes,
            "event": event,
            "allow": False,
            "nonce": nonce,
            "created_at": time.time(),
        }
        self._debug_pending[request_id] = entry
        payload = {
            "id": request_id,
            "name": name,
            "ttl_minutes": ttl_minutes,
            "nonce": nonce,
        }
        js = (
            "window.obShowAccessPrompt && window.obShowAccessPrompt("
            + json.dumps(payload, ensure_ascii=False)
            + ");"
        )
        if not android_vpn.is_screen_interactive():
            self._debug_pending.pop(request_id, None)
            return {"ok": False, "error": "screen off"}
        try:
            self._debug_run_coro(self._eval_js(js), timeout=5.0)
        except Exception as e:
            logger.debug("access prompt push: %s", e)
        # Ждём решения пользователя (до 2 минут).
        if not event.wait(timeout=120.0):
            self._debug_pending.pop(request_id, None)
            return {"ok": False, "error": "timeout"}
        self._debug_pending.pop(request_id, None)
        if not entry.get("allow"):
            return {"ok": False, "error": "denied"}
        token = secrets.token_hex(5)
        grant = {
            "id": secrets.token_hex(4),
            "name": name,
            "token": token,
            "created_at": int(time.time()),
            "expires_at": int(time.time()) + ttl_minutes * 60,
        }
        self._debug_grants.append(grant)
        self._save_debug_grants()
        self._debug_schedule_push_settings()
        logger.info("MCP: доступ выдан %r на %d мин", name, ttl_minutes)
        return {
            "ok": True,
            "token": token,
            "name": name,
            "expires_at": grant["expires_at"],
            "ttl_minutes": ttl_minutes,
        }

    def _debug_handle_decision(self, msg: dict) -> None:
        request_id = str(msg.get("id") or "")
        entry = self._debug_pending.get(request_id)
        if entry is None:
            return
        if str(msg.get("nonce") or "") != str(entry.get("nonce") or ""):
            logger.warning("MCP: решение по доступу с неверным nonce отклонено")
            return
        entry["allow"] = bool(msg.get("allow"))
        entry["event"].set()

    def _debug_validate_access(self, token: str, name: str) -> bool:
        import time

        now = int(time.time())
        for session in self._debug_sessions:
            if session.get("token") == token and session.get("username") == name:
                return True
        for grant in self._debug_grants:
            if grant.get("token") != token:
                continue
            if grant.get("name") != name:
                continue
            if int(grant.get("expires_at") or 0) <= now:
                continue
            return True
        return False

    def _debug_list_grants(self) -> list[dict]:
        import time

        now = int(time.time())
        out = []
        for grant in self._debug_grants:
            out.append({
                "id": grant.get("id"),
                "name": grant.get("name"),
                "created_at": grant.get("created_at"),
                "expires_at": grant.get("expires_at"),
                "expired": int(grant.get("expires_at") or 0) <= now,
            })
        return out

    def _debug_revoke_grant(self, grant_id: str) -> bool:
        before = len(self._debug_grants)
        self._debug_grants = [
            g for g in self._debug_grants if g.get("id") != grant_id
        ]
        if len(self._debug_grants) == before:
            return False
        self._save_debug_grants()
        self._debug_schedule_push_settings()
        logger.info("MCP: доступ %s отозван", grant_id)
        return True

    def _debug_schedule_push_settings(self) -> None:
        """Перерисовать список доступов в UI (безопасно из любого потока)."""
        loop = self._main_loop
        if loop is None or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._push_settings())
            )
        except Exception as e:
            logger.debug("debug push settings: %s", e)

    def _save_debug_grants(self) -> None:
        self.config.set("debug_grants", list(self._debug_grants))
        self.config.save()

    # ── долговременные сессии MCP ──────────────────────────────────────
    def _debug_session_request(self, name: str) -> dict:
        """Фаза 1: пользователь подтверждает, агенту выдаётся 6-значный код."""
        import secrets
        import time

        self._debug_prune_session_pending()
        request_id = secrets.token_hex(4)
        nonce = secrets.token_hex(16)
        code = f"{secrets.randbelow(1_000_000):06d}"
        decision = threading.Event()
        code_event = threading.Event()
        entry = {
            "id": request_id,
            "name": name,
            "code": code,
            "decision": decision,
            "code_event": code_event,
            "allow": False,
            "nonce": nonce,
            "created_at": time.time(),
        }
        self._debug_session_pending[request_id] = entry
        payload = {"id": request_id, "name": name, "nonce": nonce}
        js = (
            "window.obShowSessionPrompt && window.obShowSessionPrompt("
            + json.dumps(payload, ensure_ascii=False)
            + ");"
        )
        if not android_vpn.is_screen_interactive():
            self._debug_session_pending.pop(request_id, None)
            return {"ok": False, "error": "screen off"}
        try:
            self._debug_run_coro(self._eval_js(js), timeout=5.0)
        except Exception as e:
            logger.debug("session prompt push: %s", e)
        if not decision.wait(timeout=120.0):
            self._debug_session_pending.pop(request_id, None)
            return {"ok": False, "error": "timeout"}
        if not entry.get("allow"):
            self._debug_session_pending.pop(request_id, None)
            return {"ok": False, "error": "denied"}
        logger.info("MCP: запрошена долговременная сессия %r", name)
        return {
            "ok": True,
            "code": code,
            "name": name,
            "instructions": (
                "Попроси пользователя ввести код " + code + " в приложении "
                "Obxod-BOX (окно «Долговременная сессия»). Затем вызови "
                "GET /session/wait?name=" + name + "&code=" + code
                + " — соединение будет ждать ввода кода."
            ),
        }

    def _debug_prune_session_pending(self) -> None:
        """Убирает запросы, по которым код так и не ввели (10 минут)."""
        import time

        now = time.time()
        for request_id, entry in list(self._debug_session_pending.items()):
            if now - float(entry.get("created_at") or 0) > 600:
                self._debug_session_pending.pop(request_id, None)

    def _debug_session_wait(self, name: str, code: str) -> dict:
        """Фаза 2: long-poll до ввода кода пользователем."""
        import secrets
        import time

        entry = None
        for candidate in self._debug_session_pending.values():
            if candidate.get("name") == name and candidate.get("code") == code:
                entry = candidate
                break
        if entry is None:
            return {"ok": False, "error": "unknown session request"}
        if not entry["code_event"].wait(timeout=300.0):
            return {"ok": False, "error": "timeout"}
        self._debug_session_pending.pop(entry["id"], None)
        token = secrets.token_urlsafe(32)
        session = {
            "username": name,
            "token": token,
            "created_at": int(time.time()),
        }
        self._debug_sessions.append(session)
        self._save_debug_sessions()
        self._debug_schedule_push_settings()
        logger.info("MCP: долговременная сессия %r создана", name)
        return {
            "ok": True,
            "username": name,
            "token": token,
            "prompt": (
                "Сохрани username и token: дальше передавай их в заголовках "
                "X-Agent-Name и Authorization: Bearer <token>. "
                "Токен бессрочный, пока пользователь не отзовёт сессию."
            ),
        }

    def _debug_handle_session_decision(self, msg: dict) -> None:
        request_id = str(msg.get("id") or "")
        entry = self._debug_session_pending.get(request_id)
        if entry is None:
            return
        if str(msg.get("nonce") or "") != str(entry.get("nonce") or ""):
            logger.warning("MCP: решение по сессии с неверным nonce отклонено")
            return
        entry["allow"] = bool(msg.get("allow"))
        entry["decision"].set()

    def _debug_handle_session_code(self, msg: dict) -> None:
        """Пользователь ввёл код — подтверждаем ожидающий запрос."""
        code = str(msg.get("code") or "").strip()
        if not code:
            return
        nonce = str(msg.get("nonce") or "")
        for entry in list(self._debug_session_pending.values()):
            if entry.get("code") == code and str(entry.get("nonce") or "") == nonce:
                entry["allow"] = True
                entry["code_event"].set()
                return
        logger.info("MCP: введён неизвестный код сессии")

    def _debug_list_sessions(self) -> list[dict]:
        return [
            {
                "username": s.get("username"),
                "created_at": s.get("created_at"),
            }
            for s in self._debug_sessions
        ]

    def _debug_revoke_session(self, username: str) -> bool:
        before = len(self._debug_sessions)
        self._debug_sessions = [
            s for s in self._debug_sessions if s.get("username") != username
        ]
        if len(self._debug_sessions) == before:
            return False
        self._save_debug_sessions()
        self._debug_schedule_push_settings()
        logger.info("MCP: сессия %r отозвана", username)
        return True

    def _save_debug_sessions(self) -> None:
        self.config.set("debug_sessions", list(self._debug_sessions))
        self.config.save()

    # ------------------------------------------------------------------
    # Трей
    # ------------------------------------------------------------------
    def _install_tray(self) -> None:
        if self._tray_installed:
            return
        if not supports_system_tray():
            logger.info("System tray not supported on %s", get_platform().value)
            return

        assets = app_paths.assets_dir()
        # Трей: компактная иконка, а не полноразмерный логотип.
        icon_path = assets / "icon.ico"
        if not icon_path.exists():
            icon_path = assets / "icon.png"
        if not icon_path.exists():
            icon_path = assets / "logo500x500.png"
        callbacks = TrayCallbacks(
            on_open=lambda: self._ui_deferred(self._restore_from_tray),
            on_exit=lambda: self._ui_deferred(self._exit_from_tray),
        )
        backend = create_tray(
            callbacks,
            icon_path=str(icon_path) if icon_path.exists() else None,
        )
        ok = backend.install()
        if ok:
            self._tray_backend = backend
            self._tray_installed = True
            logger.info("Tray backend installed (%s)", type(backend).__name__)
        else:
            logger.warning("Tray backend failed to install")

    def _schedule_install_tray(self) -> None:
        """Ставит трей на UI-потоке через BeginInvoke.

        Гарантирует, что NotifyIcon окажется привязан к потоку с message
        pump, даже если Toga дёрнет on_webview_load из неглавного потока.
        """
        if self._tray_installed:
            return
        try:
            native = self.window._impl.native
            if (
                _SysAction is not None
                and getattr(native, "IsHandleCreated", False)
            ):
                native.BeginInvoke(_SysAction(self._install_tray))
                return
        except Exception as e:
            logger.debug("schedule install tray failed: %s", e)
        # Фолбэк — ставим как есть.
        self._install_tray()

    def _ui(self, fn) -> None:
        """Выполнить fn на UI-потоке главного окна (BeginInvoke)."""
        try:
            native = self.window._impl.native
            if _SysAction is not None and hasattr(native, "IsHandleCreated") and native.IsHandleCreated:
                if native.InvokeRequired:
                    native.BeginInvoke(_SysAction(fn))
                    return
            fn()
        except Exception as e:
            logger.debug("UI marshal failed, calling directly: %s", e)
            try:
                fn()
            except Exception as e2:
                logger.warning("UI callback failed: %s", e2)

    def _ui_deferred(self, fn) -> None:
        """Всегда ставит fn в очередь UI-потока, даже если мы уже на нём.

        Обработчики WinForms-меню (ContextMenuStrip/ToolStripMenuItem.Click)
                крутят вложенный модальный цикл. Синхронный Show/Hide/SetBounds внутри
                него ломает message pump — окно перестаёт отвечать. Поэтому «Открыть» и
        «Выход» из трея выполняются только после выхода из обработчика.
        """
        try:
            native = self.window._impl.native
            if (
                _SysAction is not None
                and hasattr(native, "IsHandleCreated")
                and native.IsHandleCreated
            ):
                native.BeginInvoke(_SysAction(fn))
                return
        except Exception as e:
            logger.debug("deferred UI marshal failed: %s", e)
        self._ui(fn)

    def _on_tray_mouse_up(self, sender, event) -> None:
        try:
            is_left = False
            if _MouseButtons is not None:
                is_left = event.Button == _MouseButtons.Left
            else:
                is_left = int(event.Button) in (1048576, 1)
            if is_left:
                self._ui(self._restore_from_tray)
        except Exception as e:
            logger.debug("tray mouse up: %s", e)

    def _dispose_tray(self) -> None:
        backend = self._tray_backend
        self._tray_backend = None
        self._tray = None
        self._tray_menu = None
        self._tray_installed = False
        if backend is not None:
            try:
                backend.dispose()
            except Exception as e:
                logger.debug("tray dispose: %s", e)

    def _toga_on_close(self, window, **kwargs):
        if is_mobile():
            # На Android window.hide() — no-op, и флаг «скрыто в трей»
            # заморозил бы все JS-пушы. Выходим по-настоящему.
            self.prepare_for_exit()
            self.app.exit()
            return True
        if self._user_requested_exit:
            try:
                self._dispose_tray()
            except Exception as exc:
                logger.debug("_toga_on_close: %s", exc)
            return True
        self.request_hide_to_tray()
        return False

    def request_hide_to_tray(self) -> None:
        try:
            native = self.window._impl.native
            if _SysAction is not None and getattr(native, "IsHandleCreated", True):
                native.BeginInvoke(_SysAction(self._hide_to_tray))
            else:
                self._hide_to_tray()
        except Exception as e:
            logger.debug("schedule hide failed: %s", e)
            try:
                self._hide_to_tray()
            except Exception as exc:
                logger.debug("request_hide_to_tray: %s", exc)

    def prepare_for_exit(self) -> None:
        """Вызвать перед реальным выходом (dispose tray, stop xray)."""
        self._user_requested_exit = True
        self._stop_shake_detector()
        self._stop_debug_server()
        self._dispose_tray()
        server = getattr(self.app, "_instance_server", None)
        if server is not None:
            try:
                server.stop()
            except Exception as e:
                logger.debug("instance server stop: %s", e)
        if is_mobile():
            # На Android supervisor'а нет: если не остановить ядро и сервис
            # синхронно, процесс умрёт раньше, чем daemon-поток дойдёт до
            # stop(), и TUN останется без читателя.
            try:
                self.xray_manager.stop()
            except Exception as e:
                logger.debug("xray stop on exit (mobile): %s", e)
            try:
                android_vpn.stop_service()
            except Exception as e:
                logger.debug("vpn service stop on exit: %s", e)
        else:
            # stop() ходит в сокет supervisor'а до 4с — не держим UI.
            # Супервизор сам убьёт xray, если не успеем.
            try:
                threading.Thread(
                    target=self.xray_manager.stop,
                    name="xray-stop-on-exit",
                    daemon=True,
                ).start()
            except Exception as e:
                logger.debug("xray stop on exit: %s", e)
        try:
            native = self.window._impl.native
            try:
                native.ShowInTaskbar = True
            except Exception as exc:
                logger.debug("prepare_for_exit: %s", exc)
        except Exception as exc:
            logger.debug("prepare_for_exit: %s", exc)

    # ------------------------------------------------------------------
    # Геометрия окна
    # ------------------------------------------------------------------
    def _clamp_size(self, width: int, height: int) -> tuple[int, int]:
        width = int(width) if width else 0
        height = int(height) if height else 0
        if width < TRAY_MIN_WIDTH or height < TRAY_MIN_HEIGHT:
            dw, dh = self._saved_normal_size
            if dw >= TRAY_MIN_WIDTH and dh >= TRAY_MIN_HEIGHT:
                width = max(width, dw)
                height = max(height, dh)
        if width < TRAY_MIN_WIDTH or height < TRAY_MIN_HEIGHT:
            width, height = TRAY_DEFAULT_SIZE
        return int(width), int(height)

    def _capture_bounds(self) -> tuple[int, int, int, int]:
        native = self.window._impl.native
        left = top = None
        width = height = None

        try:
            state = int(native.WindowState)
            cur_w, cur_h = int(native.Width), int(native.Height)
            cur_l, cur_t = int(native.Left), int(native.Top)
            if state == 0 and cur_w >= TRAY_MIN_WIDTH and cur_h >= TRAY_MIN_HEIGHT:
                left, top, width, height = cur_l, cur_t, cur_w, cur_h
        except Exception as exc:
            logger.debug("_capture_bounds: %s", exc)

        if width is None or height is None:
            try:
                rb = native.RestoreBounds
                rw, rh = int(rb.Width), int(rb.Height)
                if rw >= TRAY_MIN_WIDTH and rh >= TRAY_MIN_HEIGHT:
                    width, height = rw, rh
                    left = int(rb.X) if left is None else left
                    top = int(rb.Y) if top is None else top
            except Exception as exc:
                logger.debug("_capture_bounds: %s", exc)

        if width is None or height is None:
            try:
                sw, sh = self._saved_normal_size
                if sw >= TRAY_MIN_WIDTH and sh >= TRAY_MIN_HEIGHT:
                    width, height = int(sw), int(sh)
            except Exception as exc:
                logger.debug("_capture_bounds: %s", exc)

        width, height = self._clamp_size(width or 0, height or 0)

        if left is None or top is None or left < -5000 or top < -5000:
            try:
                left, top = int(native.Left), int(native.Top)
            except Exception:
                left, top = 100, 100
        if left < -5000 or top < -5000:
            left, top = 100, 100

        return int(left), int(top), int(width), int(height)

    def _apply_bounds(self, left: int, top: int, width: int, height: int) -> None:
        width, height = self._clamp_size(width, height)
        native = self.window._impl.native
        try:
            native.WindowState = _window_state_normal()
        except Exception as exc:
            logger.debug("_apply_bounds: %s", exc)
        # Только native.SetBounds. НЕ дублируем через self.window.size:
        # Toga переводит window.size в ClientSize, что прибавляет размер
        # рамки к текущему outer-размеру и приводит к «расползанию» окна
        # на каждом цикле hide → restore.
        try:
            native.SetBounds(int(left), int(top), int(width), int(height))
        except Exception:
            try:
                native.Width = int(width)
                native.Height = int(height)
                native.Left = int(left)
                native.Top = int(top)
            except Exception as e:
                logger.debug("native bounds apply failed: %s", e)
        self._saved_normal_size = (int(width), int(height))
        self._saved_bounds = (int(left), int(top), int(width), int(height))

    def _hide_to_tray(self) -> None:
        if self._is_hidden_to_tray:
            return
        try:
            native = self.window._impl.native
            self._saved_bounds = self._capture_bounds()
            # ?????? ?? ???????? bounds ????? minimize/resize race
            try:
                left, top, width, height = self._saved_bounds
                width, height = self._clamp_size(width, height)
                self._saved_bounds = (left, top, width, height)
            except Exception as exc:
                logger.debug("_hide_to_tray: %s", exc)

            self._is_hidden_to_tray = True
            self._last_js_visible = False
            # JS best-effort; не блокируем hide если webview завис
            self._schedule_js_best_effort(
                "window.setWindowVisible && window.setWindowVisible(false);"
            )

            try:
                if hasattr(native, "WindowState") and int(native.WindowState) != 0:
                    native.WindowState = _window_state_normal()
            except Exception as exc:
                logger.debug("_hide_to_tray: %s", exc)

            try:
                if hasattr(native, "ShowInTaskbar"):
                    native.ShowInTaskbar = False
            except Exception as exc:
                logger.debug("_hide_to_tray: %s", exc)

            hidden = False
            try:
                if hasattr(native, "Hide"):
                    native.Hide()
                    hidden = True
            except Exception as exc:
                logger.debug("_hide_to_tray: %s", exc)
            if not hidden:
                try:
                    if hasattr(native, "Visible"):
                        native.Visible = False
                        hidden = True
                except Exception as exc:
                    logger.debug("_hide_to_tray: %s", exc)
            if not hidden:
                try:
                    self.window.hide()
                    hidden = True
                except Exception as exc:
                    logger.debug("_hide_to_tray: %s", exc)

            if not hidden:
                self._is_hidden_to_tray = False
                logger.warning("hide to tray failed — окно осталось видимым")
                return

            logger.info("Окно скрыто в трей (bounds=%s)", self._saved_bounds)
        except Exception as e:
            self._is_hidden_to_tray = False
            logger.warning("hide to tray failed: %s", e)

    def _force_foreground(self, native) -> None:
        """Поднять окно на передний план.

        Без TopMost-качелей и без AttachThreadInput: сцепка input-очередей
        без гарантированного detach оставляет окно без ввода до перезапуска.
        """
        try:
            native.Activate()
            native.BringToFront()
        except Exception as exc:
            logger.debug("_force_foreground: %s", exc)

        if sys.platform != "win32":
            return
        try:
            hwnd = int(native.Handle.ToInt64())
        except Exception:
            try:
                hwnd = int(native.Handle.ToInt32())
            except Exception:
                return
        if not hwnd:
            return

        try:
            user32 = ctypes.windll.user32

            SW_SHOW = 5
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_SHOW)
            user32.ShowWindow(hwnd, SW_RESTORE)

            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        except Exception as e:
            logger.debug("force foreground win32 failed: %s", e)



    # Минимальный «нормальный» размер WebView; меньше — считаем сломанным layout
    _WEBVIEW_BROKEN_PX = 120

    def _webview_is_broken(self) -> bool:
        """True если native WebView подозрительно маленький (после Hide/Show)."""
        try:
            wv = self.webview._impl.native
            w, h = int(wv.Width), int(wv.Height)
            return w < self._WEBVIEW_BROKEN_PX or h < self._WEBVIEW_BROKEN_PX
        except Exception:
            return False

    def _relayout_webview(self, *, force: bool = False) -> None:
        """Починить WebView только если он схлопнулся (или force=True).

        Dock=Fill — ок для ресайза пользователем: контрол следует за ClientSize.
        Явный SetBounds — только чтобы вытащить из stale 50×50; размеры берём
        из *текущего* ClientSize, не из сохранённых bounds окна.
        """
        if self._is_resizing and not force:
            return
        if not force and not self._webview_is_broken():
            return

        try:
            wv = self.webview._impl.native
        except Exception:
            wv = None
        if wv is None:
            return

        try:
            form = self.window._impl.native
        except Exception:
            form = None

        # Dock Fill — после этого ручной ресайз окна сам тянет WebView
        try:
            if hasattr(wv, "Dock"):
                wv.Dock = _dock_fill()
        except Exception as e:
            logger.debug("webview Dock=Fill failed: %s", e)

        parent = None
        try:
            parent = wv.Parent
        except Exception as exc:
            logger.debug("_relayout_webview: %s", exc)

        cw = ch = None
        for src in (parent, form):
            if src is None:
                continue
            try:
                cs = src.ClientSize
                cw, ch = int(cs.Width), int(cs.Height)
                if cw >= self._WEBVIEW_BROKEN_PX and ch >= self._WEBVIEW_BROKEN_PX:
                    break
            except Exception:
                try:
                    cw, ch = int(src.Width), int(src.Height)
                    if cw >= self._WEBVIEW_BROKEN_PX and ch >= self._WEBVIEW_BROKEN_PX:
                        break
                except Exception as exc:
                    logger.debug("_relayout_webview: %s", exc)

        if cw and ch and cw >= self._WEBVIEW_BROKEN_PX and ch >= self._WEBVIEW_BROKEN_PX:
            try:
                # Anchor none while setting bounds if needed, then dock again
                if hasattr(wv, "SetBounds"):
                    wv.SetBounds(0, 0, cw, ch)
                else:
                    wv.Left, wv.Top, wv.Width, wv.Height = 0, 0, cw, ch
            except Exception as e:
                logger.debug("webview SetBounds failed: %s", e)
        else:
            logger.warning("relayout: skip SetBounds, client=%sx%s", cw, ch)

        for obj in (wv, parent, form):
            if obj is None:
                continue
            for meth in ("PerformLayout",):
                try:
                    getattr(obj, meth)()
                except Exception as exc:
                    logger.debug("_relayout_webview: %s", exc)
            try:
                if hasattr(obj, "Invalidate"):
                    obj.Invalidate(True)
            except Exception as exc:
                logger.debug("_relayout_webview: %s", exc)

        try:
            logger.info(
                "WebView relayout (force=%s): %sx%s",
                force,
                getattr(wv, "Width", "?"),
                getattr(wv, "Height", "?"),
            )
        except Exception as exc:
            logger.debug("_relayout_webview: %s", exc)

    def _cancel_relayout_timers(self) -> None:
        for attr in ("_relayout_timer1", "_relayout_timer2"):
            t = getattr(self, attr, None)
            if t is not None:
                try:
                    t.cancel()
                except Exception as exc:
                    logger.debug("_cancel_relayout_timers: %s", exc)
                setattr(self, attr, None)

    def _schedule_relayout_webview(self) -> None:
        """Force сразу + отложенная проверка *только если всё ещё broken*."""
        self._cancel_relayout_timers()
        try:
            self._relayout_webview(force=True)
        except Exception as e:
            logger.debug("relayout force: %s", e)

        def _deferred():
            try:
                # Не трогаем, если юзер уже ресайзит или WebView уже нормальный
                if self._is_resizing:
                    return
                if not self._webview_is_broken():
                    return
                self._ui(lambda: self._relayout_webview(force=True))
            except Exception as e:
                logger.debug("deferred relayout: %s", e)

        try:
            self._relayout_timer1 = threading.Timer(0.2, _deferred)
            self._relayout_timer1.daemon = True
            self._relayout_timer1.start()
            self._relayout_timer2 = threading.Timer(0.6, _deferred)
            self._relayout_timer2.daemon = True
            self._relayout_timer2.start()
        except Exception as exc:
            logger.debug("_deferred: %s", exc)

    def _restore_from_tray(self) -> None:
        try:
            native = self.window._impl.native
            bounds = self._saved_bounds or self._capture_bounds()
            left, top, width, height = bounds

            self._apply_bounds(left, top, width, height)

            try:
                if hasattr(native, "ShowInTaskbar"):
                    native.ShowInTaskbar = True
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)
            try:
                if hasattr(native, "Visible"):
                    native.Visible = True
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)
            try:
                if hasattr(native, "Show"):
                    native.Show()
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)
            try:
                self.window.show()
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

            self._apply_bounds(left, top, width, height)

            try:
                self._apply_dark_titlebar()
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)
            try:
                if (
                    _SysAction is not None
                    and hasattr(native, "IsHandleCreated")
                    and native.IsHandleCreated
                ):
                    native.BeginInvoke(_SysAction(self._apply_dark_titlebar))
            except Exception as e:
                logger.debug("deferred dark titlebar failed: %s", e)

            try:
                if hasattr(native, "Invalidate"):
                    native.Invalidate(True)
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

            try:
                self._force_foreground(native)
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

            try:
                wv = self.webview._impl.native
                if wv is not None:
                    try:
                        wv.Focus()
                    except Exception as exc:
                        logger.debug("_restore_from_tray: %s", exc)
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

            # WebView2 после Hide() часто залипает на крошечном размере (50×50)
            # и серый фон окна — это пустой клиент вокруг него.
            try:
                self._schedule_relayout_webview()
            except Exception as e:
                logger.debug("relayout after restore: %s", e)

            # Сначала снимаем флаг hidden, потом JS — чтобы poller снова пушил статус
            self._is_hidden_to_tray = False
            self._last_js_visible = None  # force re-sync
            self._schedule_js_best_effort(
                "window.setWindowVisible && window.setWindowVisible(true);"
            )
            # Повтор через 200ms — WebView2 часто «проглатывает» первый inject после Hide
            try:
                t = threading.Timer(
                    0.2,
                    lambda: self._schedule_js_best_effort(
                        "window.setWindowVisible && window.setWindowVisible(true);"
                    ),
                )
                t.daemon = True
                t.start()
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

            try:
                loop = self._main_loop
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(
                        lambda: asyncio.ensure_future(self._repush_state())
                    )
            except Exception as e:
                logger.debug("re-push schedule failed: %s", e)

            logger.info("Окно восстановлено из трея (bounds=%s)", self._saved_bounds)
        except Exception as e:
            logger.warning("restore from tray failed: %s", e)
            # Не оставляем флаг в True если окно уже показали
            try:
                self._is_hidden_to_tray = False
            except Exception as exc:
                logger.debug("_restore_from_tray: %s", exc)

    def _exit_from_tray(self) -> None:
        """Полный выход из меню трея.

        app.exit() откладываем через BeginInvoke: вызов Application.Exit()
        из середины обработчика WinForms-меню ломает dispose формы.
        """
        logger.info("Выход из приложения по команде из трея")
        self.prepare_for_exit()

        def _do_exit():
            try:
                self.app.exit()
            except Exception as e:
                logger.warning("app.exit() failed: %s", e)

        try:
            native = self.window._impl.native
            if (
                _SysAction is not None
                and hasattr(native, "IsHandleCreated")
                and native.IsHandleCreated
            ):
                native.BeginInvoke(_SysAction(_do_exit))
                return
        except Exception as e:
            logger.debug("schedule app.exit failed: %s", e)
        _do_exit()

    # ------------------------------------------------------------------
    # Защита размера окна
    # ------------------------------------------------------------------
    def _install_size_guard(self) -> None:
        if sys.platform != "win32":
            return
        try:
            native = self.window._impl.native
            native.Resize += self._on_native_resize
            logger.info("Size guard установлен (saved=%s)", self._saved_normal_size)
        except Exception as e:
            logger.debug("Не удалось установить size guard: %s", e)

    def _on_native_resize(self, sender, event) -> None:
        try:
            # Юзер тянет окно — не даём отложенному relayout перебить размер
            self._cancel_relayout_timers()
            native = self.window._impl.native

            try:
                state_int = int(native.WindowState)
            except Exception:
                state_int = -1

            if state_int == 1:
                if self._is_hidden_to_tray or self._handling_minimize:
                    return
                self._handling_minimize = True
                try:
                    self._saved_bounds = self._capture_bounds()
                    try:
                        native.WindowState = _window_state_normal()
                    except Exception as exc:
                        logger.debug("_on_native_resize: %s", exc)
                    # Hide на UI-потоке; флаг снимаем только после _hide_to_tray
                    def _do_hide():
                        try:
                            self._hide_to_tray()
                        except Exception as e:
                            logger.warning("_hide_to_tray failed in minimize handler: %s", e)
                        finally:
                            # Гарантированно сбрасываем флаг, даже при ошибке
                            self._handling_minimize = False
                    if _SysAction is not None:
                        native.BeginInvoke(_SysAction(_do_hide))
                    else:
                        _do_hide()
                    logger.info("Minimize → трей (bounds=%s)", self._saved_bounds)
                except Exception as e:
                    self._handling_minimize = False
                    logger.warning("Minimize handler error: %s", e)
                return

            if self._is_hidden_to_tray or self._handling_minimize:
                return

            self._is_resizing = True
            if self._resize_timer is not None:
                self._resize_timer.cancel()
            self._resize_timer = threading.Timer(0.5, self._clear_resize_flag)
            self._resize_timer.daemon = True
            self._resize_timer.start()

            if state_int in (0, 2):
                self._sync_js_visible(True)

            try:
                nw, nh = int(native.Width), int(native.Height)
            except Exception:
                nw, nh = self.window.size
            if (
                state_int == 0
                and nw >= TRAY_MIN_WIDTH
                and nh >= TRAY_MIN_HEIGHT
            ):
                self._saved_normal_size = (nw, nh)
                try:
                    self._saved_bounds = (
                        int(native.Left),
                        int(native.Top),
                        nw,
                        nh,
                    )
                except Exception as exc:
                    logger.debug("_do_hide: %s", exc)
        except Exception as e:
            logger.debug("resize handler error: %s", e)

    def _sync_js_visible(self, visible: bool) -> None:
        if self._last_js_visible == visible:
            return
        self._last_js_visible = visible
        # Don't sync visibility when hidden to tray
        if self._is_hidden_to_tray:
            return
        js = (
            "window.setWindowVisible && "
            f"window.setWindowVisible({str(visible).lower()});"
        )
        self._schedule_js(js)

    def _clear_resize_flag(self) -> None:
        self._is_resizing = False

    def _render_html(self) -> str:
        mode = self.config.mode
        initial_mode = json.dumps(mode)
        return (
            _load_ui_html()
            .replace('"__INITIAL_MODE__"', initial_mode)
            .replace("__IS_MOBILE__", "true" if is_mobile() else "false")
            .replace("__APP_VERSION__", APP_VERSION)
        )

    # ------------------------------------------------------------------
    # WebView / сообщения
    # ------------------------------------------------------------------
    def _on_navigation_starting(self, widget, url: str | None = None, **kwargs) -> bool:
        if not url:
            return True
        parsed_url = urlparse(url)
        if parsed_url.scheme != "https" or parsed_url.netloc != "obxod.local":
            return True
        mode = parse_qs(parsed_url.query).get("mode", [None])[0]
        self._save_mode(mode)
        return False

    def _on_webview_load(self, widget, **kwargs):
        try:
            self._main_loop = asyncio.get_running_loop()
            # Прокидываем loop в XrayManager — ему нужно ставить задачи
            # из рабочих потоков (asyncio.to_thread(start/stop)).
            self.xray_manager.bind_loop(self._main_loop)
        except RuntimeError:
            self._main_loop = None

        # Новая страница — мост снова рабочий
        self._js_bridge_reset()

        if self._mobile_splash_phase:
            # Нативный splash уже снят. На мобиле проверять при загрузке
            # нечего — сразу показываем основной UI, а bootstrap (geo,
            # ядро) догоняем в фоне.
            self._mobile_splash_phase = False
            asyncio.create_task(self._mobile_show_main_ui())
            return

        if self._loading_phase:
            # Загрузочный экран: мост и bootstrap ещё не нужны.
            self._loading_phase = False
            asyncio.create_task(self._swap_to_main_ui())
            return

        if self._pending_main_ui:
            # Основной UI загружен после загрузочного экрана: мост и bootstrap
            # запускаются здесь, а не в _swap_to_main_ui, иначе поллер
            # стартовал бы на загрузочной странице.
            self._pending_main_ui = False
            self._install_web_message_handler()
            if not self._ready_notified:
                self._ready_notified = True
                self._schedule_install_tray()
                self._start_background_tasks()
                if self.on_ready:
                    self.on_ready()
            return

        self._install_web_message_handler()

        if not self._ready_notified:
            self._ready_notified = True
            self._schedule_install_tray()
            self._start_background_tasks()
            if self.on_ready:
                self.on_ready()
        else:
            asyncio.create_task(self._repush_state())

    async def _mobile_show_main_ui(self) -> None:
        """Android: сразу основной UI, без загрузочного экрана.

        set_content нельзя вызывать из колбэка загрузки WebView — только
        со следующего тика UI-потока.
        """
        await asyncio.sleep(0)
        self._pending_main_ui = True
        self._ui_deferred(
            lambda: self.webview.set_content("about:blank", self._render_html())
        )
        await self._mobile_bootstrap()

    async def _mobile_bootstrap(self) -> None:
        """Android: подготовка ядра и geo-файлов без загрузочного экрана."""
        try:
            await asyncio.to_thread(self._seed_builtin_routing)
            await asyncio.to_thread(self.xray_manager.ensure_geofiles)
        except Exception as e:
            logger.warning("geo-файлы не скачаны: %s", e)
        try:
            await asyncio.to_thread(self.xray_manager.ensure_xray_exe)
            self._core_error = None
        except Exception as e:
            self._core_error = str(e)
            logger.info("Ядро недоступно: %s", e)
        if self._core_error is None:
            try:
                await asyncio.to_thread(self.xray_manager.get_core_version)
            except Exception as e:
                logger.debug("get_core_version: %s", e)
        await self._push_settings()

    async def _swap_to_main_ui(self) -> None:
        """Android: загрузочный экран → основной UI в том же окне."""
        try:
            await asyncio.to_thread(self._seed_builtin_routing)
            await asyncio.to_thread(self.xray_manager.ensure_geofiles)
        except Exception as e:
            logger.warning("geo-файлы не скачаны: %s", e)
        try:
            await asyncio.to_thread(self.xray_manager.ensure_xray_exe)
            self._core_error = None
        except Exception as e:
            self._core_error = str(e)
            logger.info("Ядро недоступно: %s", e)
        if self._core_error is None:
            # Встроенное ядро найдено — показываем его версию в настройках.
            try:
                await asyncio.to_thread(self.xray_manager.get_core_version)
            except Exception as e:
                logger.debug("get_core_version: %s", e)
        # set_content из колбэка загрузки — реентерабельный вызов в WebView.
        # Откладываем на следующий тик UI-потока (как в _handle_reload).
        self._pending_main_ui = True
        self._ui_deferred(
            lambda: self.webview.set_content("about:blank", self._render_html())
        )

    def _seed_builtin_routing(self) -> None:
        """Копирует встроенные пресеты в config_dir при первом запуске (Android)."""
        seed_dir = app_paths.APP_DIR / "cfg" / "routing"
        if not seed_dir.is_dir():
            return
        target_dir = app_paths.routing_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        for seed in sorted(seed_dir.glob("*.json")):
            target = target_dir / seed.name
            if not target.exists():
                shutil.copy2(seed, target)

    def _install_web_message_handler(self) -> None:
        if self._web_message_handler_installed:
            return

        # Windows WebView2 — event-driven bridge
        core_webview = getattr(self.webview._impl.native, "CoreWebView2", None)
        if core_webview is not None:
            try:
                core_webview.WebMessageReceived += WeakrefCallable(self._on_web_message)
                self._web_message_handler_installed = True
                logger.info("WebView2 message bridge installed")
                return
            except Exception as e:
                logger.warning("WebView2 bridge failed: %s", e)

        # Linux / macOS (WebKit): poll JS queue __obxodQueue
        self._web_message_handler_installed = True
        logger.info("WebKit message bridge: polling __obxodQueue")
        try:
            asyncio.create_task(self._poll_js_message_queue())
        except RuntimeError:
            logger.warning("no running loop for JS queue poller")

    def _dispatch_web_message(self, msg: dict) -> None:
        action = msg.get("action")
        logger.info("web message: %s %s", action, {k: v for k, v in msg.items() if k != "action"})
        if action == "set_mode":
            self._save_mode(msg.get("mode"))
        elif action == "reload":
            self._handle_reload()
        elif action == "import":
            asyncio.create_task(
                self._handle_import(msg.get("url"), msg.get("name"))
            )
        elif action == "update_subscription":
            asyncio.create_task(self._handle_update_subscription())
        elif action == "select_provider":
            asyncio.create_task(self._handle_provider_change(msg.get("name")))
        elif action == "select_config":
            asyncio.create_task(self._handle_config_selection(msg.get("index")))
        elif action == "toggle_connection":
            asyncio.create_task(
                self._handle_toggle_connection(bool(msg.get("force_insecure")))
            )
        elif action == "cancel_toggle":
            asyncio.create_task(self._release_ui_busy())
        elif action == "regenerate_proxy_password":
            asyncio.create_task(self._handle_regenerate_proxy_password())
        elif action == "update_setting":
            asyncio.create_task(
                self._handle_update_setting(msg.get("key"), msg.get("value"))
            )
        elif action == "notification_design_save":
            asyncio.create_task(self._handle_notification_design_save(msg))
        elif action == "notification_design_delete":
            asyncio.create_task(
                self._handle_notification_design_delete(msg.get("name"))
            )
        elif action == "notification_design_select":
            asyncio.create_task(
                self._handle_notification_design_select(msg.get("name"))
            )
        elif action == "iface_import":
            asyncio.create_task(self._handle_iface_import())
        elif action == "iface_export":
            asyncio.create_task(
                self._handle_iface_export(msg.get("type"), msg.get("name"))
            )
        elif action == "ping_all":
            asyncio.create_task(self._handle_ping_all())
        elif action == "run_diagnostics":
            asyncio.create_task(self._run_diagnostics("manual"))
        elif action == "kill_conflict_process":
            asyncio.create_task(
                self._handle_kill_conflict_process(msg.get("pid"))
            )
        elif action == "kill_conflict_processes":
            asyncio.create_task(
                self._handle_kill_conflict_processes(msg.get("pids"))
            )
        elif action == "disable_conflict_interface":
            asyncio.create_task(
                self._handle_disable_conflict_interface(msg.get("device"))
            )
        elif action == "open_url":
            asyncio.create_task(self._handle_open_url(msg.get("url")))
        elif action == "onboarding_ready":
            asyncio.create_task(self._handle_onboarding_ready())
        elif action == "onboarding_import":
            asyncio.create_task(
                self._handle_onboarding_import(msg.get("url"))
            )
        elif action == "onboarding_finish":
            self._handle_onboarding_finish(msg.get("option"))
        elif action == "star_prompt_dismiss":
            self._handle_star_prompt_dismiss()
        elif action == "set_core_version":
            asyncio.create_task(self._handle_set_core_version(msg.get("version")))
        elif action == "reset_core_version":
            asyncio.create_task(self._handle_reset_core_version())
        elif action == "resolve_core_choice":
            asyncio.create_task(self._handle_resolve_core_choice(msg.get("choice")))
        elif action == "update_geofiles":
            asyncio.create_task(self._handle_update_geofiles())
        elif action == "restart_app":
            asyncio.create_task(self._handle_restart_app())
        elif action == "settings_state":
            self._settings_open = bool(msg.get("open"))
            self._settings_tab = str(msg.get("tab") or "")
        elif action == "debug_access_decision":
            self._debug_handle_decision(msg)
        elif action == "debug_revoke_grant":
            self._debug_revoke_grant(str(msg.get("id") or ""))
            asyncio.create_task(self._push_settings())
        elif action == "debug_session_decision":
            self._debug_handle_session_decision(msg)
        elif action == "debug_session_code":
            self._debug_handle_session_code(msg)
        elif action == "debug_revoke_session":
            self._debug_revoke_session(str(msg.get("username") or ""))
            asyncio.create_task(self._push_settings())
        elif action == "copy_text":
            self._handle_copy_text(msg)
        elif action == "back_exit":
            self._finish_activity()
        elif action == "haptic":
            android_vpn.vibrate(int(msg.get("ms") or 12))
        elif action == "get_runtime_config":
            asyncio.create_task(self._handle_get_runtime_config())
        elif action == "get_xray_log":
            asyncio.create_task(self._handle_get_xray_log(msg))
        elif action == "get_xray_log_tail":
            asyncio.create_task(self._handle_get_xray_log_tail(msg))
        else:
            logger.debug("unknown web action: %r", action)

    def _handle_copy_text(self, msg: dict) -> None:
        """Копирование из WebView: на Android — через ClipboardManager."""
        text = str(msg.get("text") or "")
        if not text:
            return
        ok = android_vpn.copy_to_clipboard(text)
        logger.info("copy_text: %s", "ok" if ok else "failed")

    def _on_web_message(self, sender, event) -> None:
        try:
            raw_msg = str(event.TryGetWebMessageAsString())
        except Exception as exc:
            logger.warning("Не удалось прочитать сообщение WebView2: %s", exc)
            return

        try:
            msg = json.loads(raw_msg)
        except json.JSONDecodeError:
            msg = {"action": "set_mode", "mode": raw_msg}

        if isinstance(msg, dict):
            self._dispatch_web_message(msg)

    def _queue_js_state(self, kind: str, payload: dict) -> None:
        """Кладёт payload в pending — применится внутри poll (единственный надёжный канал на WebKit)."""
        if not hasattr(self, "_pending_js"):
            self._pending_js: dict[str, dict] = {}
        self._pending_js[kind] = payload

    async def _poll_js_message_queue(self) -> None:
        """Двусторонний мост WebKit:
        - JS→Python: __obxodQueue
        - Python→JS: pending state/routing/settings/status вшиваются в тот же evaluate
        """
        while True:
            try:
                if getattr(self, "_is_hidden_to_tray", False):
                    await asyncio.sleep(0.4)
                    continue
                # Additional safety: don't evaluate JS on hidden window
                if self._is_hidden_to_tray:
                    await asyncio.sleep(0.4)
                    continue

                pending = getattr(self, "_pending_js", None) or {}
                # забираем снимок и очищаем до await (новые push'и подождут следующий тик)
                self._pending_js = {}

                inject_parts: list[str] = []
                if "state" in pending:
                    inject_parts.append(
                        "try{if(window.applyAppState)window.applyAppState("
                        + json.dumps(pending["state"], ensure_ascii=True)
                        + ");}catch(e){console.error('applyAppState',e);}"
                    )
                if "routing" in pending:
                    inject_parts.append(
                        "try{var _r="
                        + json.dumps(pending["routing"], ensure_ascii=True)
                        + ";if(window.setRoutingSets)window.setRoutingSets(_r.sets,_r.active);}"
                        "catch(e){console.error('setRoutingSets',e);}"
                    )
                if "settings" in pending:
                    inject_parts.append(
                        "try{if(window.setSettings)window.setSettings("
                        + json.dumps(pending["settings"], ensure_ascii=True)
                        + ");}catch(e){console.error('setSettings',e);}"
                    )
                if "core_info" in pending:
                    inject_parts.append(
                        "try{if(window.setCoreInfo)window.setCoreInfo("
                        + json.dumps(pending["core_info"], ensure_ascii=True)
                        + ");}catch(e){console.error('setCoreInfo',e);}"
                    )
                if "xray_status" in pending:
                    st = pending["xray_status"]
                    inject_parts.append(
                        "try{if(window.setXrayStatus)window.setXrayStatus("
                        + json.dumps(st.get("status"), ensure_ascii=True) + ","
                        + json.dumps(st.get("message") or "", ensure_ascii=True)
                        + ");}catch(e){console.error('setXrayStatus',e);}"
                    )

                inject = "".join(inject_parts)
                js = (
                    "(function(){"
                    + inject
                    + "var q=window.__obxodQueue||[];"
                    "window.__obxodQueue=[];"
                    "return JSON.stringify(q);"
                    "})()"
                )

                # Safety check: don't evaluate JS when window is hidden to tray
                if self._is_hidden_to_tray:
                    await asyncio.sleep(0.12)
                    continue

                raw = await self._eval_js(js)
                items: list = []
                if raw is None or raw == "" or raw == "null":
                    await asyncio.sleep(0.12)
                    continue
                if isinstance(raw, (list, tuple)):
                    items = list(raw)
                else:
                    text = str(raw).strip()
                    if text.startswith('"') and text.endswith('"'):
                        try:
                            text = json.loads(text)
                        except json.JSONDecodeError as exc:
                            logger.debug("_poll_js_message_queue: %s", exc)
                    try:
                        items = json.loads(text) if isinstance(text, str) else text
                    except json.JSONDecodeError:
                        items = []
                if not isinstance(items, list):
                    items = []
                for item in items:
                    if isinstance(item, dict):
                        self._dispatch_web_message(item)
                    elif isinstance(item, str):
                        try:
                            obj = json.loads(item)
                            if isinstance(obj, dict):
                                self._dispatch_web_message(obj)
                        except json.JSONDecodeError as exc:
                            logger.debug("_poll_js_message_queue: %s", exc)
            except Exception as e:
                logger.debug("js queue poll: %s", e)
            await asyncio.sleep(0.12)

    def _handle_reload(self) -> None:
        """Перезагрузка UI.

        NavigateToString нельзя вызывать изнутри WebMessageReceived —
        реентерабельный вызов в WebView2 вешает рендерер. Откладываем на
        следующий тик UI-потока.
        """
        logger.info("Перезагрузка UI (F5)")

        def _do_reload() -> None:
            try:
                self._ready_notified = False
                self._js_bridge_reset()
                self.webview.set_content("about:blank", self._render_html())
            except Exception as e:
                logger.warning("reload failed: %s", e)

        self._ui_deferred(_do_reload)

    async def _repush_state(self) -> None:
        try:
            providers = await asyncio.to_thread(self._list_providers)
            active = self.config.get("active_provider")
            selected_index = -1
            saved_id = self.config.get("active_config_id")
            if saved_id:
                for i, r in enumerate(self._loaded_configs):
                    if r["id"] == saved_id:
                        selected_index = i
                        break
            await self._push_state(providers, active, self._loaded_configs, selected_index)
            await self._push_settings()
            await self._push_routing_sets()
            pending = self.config.get("xray_version_pending_choice")
            if isinstance(pending, dict) and pending.get("current"):
                await self._push_js_safe(
                    "window.showCoreChoice && window.showCoreChoice("
                    + json.dumps(pending, ensure_ascii=False)
                    + ");"
                )
            status, msg = await asyncio.to_thread(
                lambda: (self.xray_manager.status, self.xray_manager.status_message)
            )
            await self._push_xray_status(status, msg)
            if self._last_diagnostics:
                await self._push_js_safe(
                    "window.showDiagnostics && window.showDiagnostics("
                    + json.dumps(self._last_diagnostics, ensure_ascii=False)
                    + ");"
                )
        except Exception as e:
            logger.debug("_repush_state failed: %s", e)

    def _save_mode(self, mode: str | None) -> None:
        if mode not in VALID_MODES:
            logger.warning("Интерфейс передал недопустимый режим: %r", mode)
            asyncio.create_task(self._release_ui_busy())
            return
        old_mode = self.config.mode
        self.config.mode = mode
        # save() — файловый I/O; на UI-потоке он лишний
        asyncio.create_task(asyncio.to_thread(self.config.save))
        logger.info("Режим из интерфейса сохранён: %s (было %s)", mode, old_mode)

        if old_mode != mode:
            asyncio.create_task(self._apply_mode_change())
        else:
            asyncio.create_task(self._release_ui_busy())

    async def _apply_mode_change(self) -> None:
        try:
            await self._restart_xray_after_mode_change_if_running()
        finally:
            # Кнопки режима заблокированы с момента клика. Снимаем
            # блокировку только когда ядро ответило (или перезапуск не нужен).
            await self._release_ui_busy()

    async def _restart_xray_after_mode_change_if_running(self) -> None:
        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if not running:
            return
        record = self._get_active_record()
        if record is None or record["kind"] != "xray":
            return
        try:
            async with self._restart_lock:
                logger.info("Перезапуск Xray после смены режима")
                await self.xray_manager.restart(record["raw"])
        except Exception as e:
            logger.error("Авто-перезапуск после смены режима упал: %s", e, exc_info=True)

    async def _restart_xray_after_routing_change(self) -> None:
        record = self._get_active_record()
        if record is None or record["kind"] != "xray":
            return
        try:
            async with self._restart_lock:
                logger.info("Перезапуск Xray после смены пресета маршрутизации")
                await self.xray_manager.restart(record["raw"])
        except Exception as e:
            logger.error(
                "Авто-перезапуск после смены маршрутизации упал: %s",
                e, exc_info=True,
            )

    # ------------------------------------------------------------------
    # JS-мост
    # ------------------------------------------------------------------
    # evaluate_javascript не имеет таймаута: если WebView2 не отвечает
    # (залипает после Hide/Show или при потере фокуса), await висит вечно и
    # держит _toggle_lock/_import_lock/_ping_lock. Поэтому — жёсткий таймаут
    # и предохранитель: после серии таймаутов перестаём дёргать WebView до
    # следующей загрузки страницы.
    _JS_TIMEOUT = 2.0
    _JS_MAX_FAILURES = 3

    def _js_bridge_ok(self) -> bool:
        return self._js_failures < self._JS_MAX_FAILURES

    def _js_bridge_failed(self, reason: str) -> None:
        self._js_failures += 1
        if self._js_failures == self._JS_MAX_FAILURES:
            logger.warning(
                "JS-мост отключён после %d сбоев (%s) — ждём перезагрузки UI",
                self._js_failures, reason,
            )

    def _js_bridge_reset(self) -> None:
        if self._js_failures:
            logger.info("JS-мост восстановлен")
        self._js_failures = 0

    async def _eval_js(self, js: str) -> object:
        """evaluate_javascript с таймаутом и учётом сбоев моста."""
        if not self._js_bridge_ok():
            return None
        try:
            return await asyncio.wait_for(
                self.webview.evaluate_javascript(js), timeout=self._JS_TIMEOUT
            )
        except asyncio.TimeoutError:
            self._js_bridge_failed("timeout")
            return None
        except Exception as e:
            self._js_bridge_failed(str(e))
            logger.debug("JS eval failed: %s", e)
            return None

    async def _push_js_raw(self, js: str) -> None:
        # Safety check: don't push JS when window is hidden to tray
        # This prevents WebView2 evaluate_javascript from hanging on hidden window
        if self._is_hidden_to_tray:
            return
        await self._eval_js(js)

    async def _push_js(self, js: str) -> None:
        if self._is_resizing or self._is_hidden_to_tray:
            return
        await self._push_js_raw(js)

    async def _push_js_safe(self, js: str) -> None:
        """Safe version that checks _is_hidden_to_tray before pushing."""
        if self._is_hidden_to_tray:
            return
        await self._push_js_raw(js)

    def onBackPressed(self) -> bool:
        """Системная «назад» на Android: закрываем настройки, не приложение."""
        if not is_mobile():
            return False
        try:
            self._schedule_js(
                "window.obxodHandleBack && window.obxodHandleBack();"
            )
        except Exception as e:
            logger.debug("onBackPressed: %s", e)
        return True

    def _handle_back(self) -> bool:
        """Синхронный ответ Java: «назад» обрабатываем сами.

        Java ждёт ответа прямо в onBackInvoked, поэтому решение принимает
        JS: он закрывает панель, а если закрывать нечего — присылает
        back_exit, и только тогда активность завершается.
        """
        if not is_mobile():
            return False
        if not self._js_bridge_ok():
            # Мост мёртв — закрываем активность, иначе «назад» не работает.
            self._finish_activity()
            return True
        self._schedule_js("window.obxodHandleBack && window.obxodHandleBack();")
        return True

    def _finish_activity(self) -> None:
        """Закрывает активность Android (аналог системного «назад»)."""
        try:
            from java import jclass  # type: ignore

            jclass("org.beeware.android.MainActivity").singletonThis.finish()
        except Exception as e:
            logger.debug("finish_activity: %s", e)

    def _schedule_js(self, js: str) -> None:
        loop = self._main_loop
        if loop is None or not loop.is_running():
            return
        # Safety check: don't schedule JS when window is hidden to tray
        if self._is_hidden_to_tray:
            return
        try:
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._push_js_safe(js))
            )
        except Exception as e:
            logger.debug("schedule_js failed: %s", e)

    def _schedule_js_best_effort(self, js: str) -> None:
        """Как _schedule_js, но глотает ошибки (критично после Hide/restore)."""
        try:
            self._schedule_js(js)
        except Exception as e:
            logger.debug("best-effort JS failed: %s", e)


    async def _xray_status_poller(self) -> None:
        last: tuple[str, str] | None = None
        while True:
            try:
                # Статус опрашиваем всегда: даже в трее нужно узнать, что
                # Xray упал, и показать уведомление. JS-пуш сам пропускается,
                # пока окно скрыто.
                cur = await asyncio.to_thread(
                    lambda: (self.xray_manager.status, self.xray_manager.status_message)
                )
                if cur != last:
                    prev = last
                    prev_status = prev[0] if prev is not None else None
                    last = cur
                    await self._push_xray_status(*cur)

                    if (
                        cur[0] == "running"
                        and prev_status != "running"
                        and not self._is_hidden_to_tray
                    ):
                        asyncio.create_task(self._run_diagnostics("connected"))
                    elif (
                        cur[0] == "error"
                        and prev_status in ("running", "starting", "stopping")
                    ):
                        title = (
                            "Не удалось подключиться"
                            if prev_status == "starting"
                            else "Соединение разорвано"
                        )
                        asyncio.create_task(
                            self._notify_connection_lost(cur[1], title)
                        )
            except Exception as e:
                logger.debug("status poller error: %s", e)
            await asyncio.sleep(1.2)

    async def _push_xray_status(self, status: str, message: str) -> None:
        if sys.platform == "win32":
            js = (
                "window.setXrayStatus("
                + json.dumps(status, ensure_ascii=True) + ", "
                + json.dumps(message or "", ensure_ascii=True)
                + ");"
            )
            await self._push_js_safe(js)
        else:
            self._queue_js_state("xray_status", {"status": status, "message": message or ""})

    async def _release_ui_busy(self) -> None:
        """Снимает блокировку кнопок, поставленную оптимистичным кликом."""
        await self._push_js_safe("window.setUiBusy && window.setUiBusy(false);")
        try:
            status, msg = await asyncio.to_thread(
                lambda: (self.xray_manager.status, self.xray_manager.status_message)
            )
            await self._push_xray_status(status, msg)
        except Exception as e:
            logger.debug("release ui busy status: %s", e)

    def _notify_user(self, title: str, message: str) -> None:
        """Системное уведомление через трей. Вызывать из UI-потока."""
        tray = self._tray_backend
        if tray is None or not hasattr(tray, "notify"):
            return
        try:
            # WinForms требует вызова из UI-потока, а notify-send на Linux
            # запускается неблокирующим Popen — поэтому зовём напрямую.
            tray.notify(title, message)
        except Exception as e:
            logger.debug("tray notify failed: %s", e)

    async def _notify_connection_lost(self, message: str, title: str) -> None:
        # Если окно свёрнуто в трей, JS-модалку никто не увидит — показываем
        # системное уведомление. В видимом окне дополнительно откроем диалог.
        text = message or "Соединение с Xray завершилось"
        for prefix in ("Соединение разорвано: ", "Соединение не установлено: "):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        self._notify_user(title, text)

        js = (
            "window.showConnectionLost && window.showConnectionLost("
            + json.dumps(text, ensure_ascii=False) + ", "
            + json.dumps(title, ensure_ascii=False)
            + ");"
        )
        await self._push_js_safe(js)

    async def _run_diagnostics(self, reason: str = "manual") -> None:
        if self._diagnostics_lock.locked():
            logger.info("Диагностика уже идёт — пропускаю (%s)", reason)
            return
        async with self._diagnostics_lock:
            self._diagnostics_generation += 1
            gen = self._diagnostics_generation
            logger.info("Запуск диагностики сети: %s", reason)
            if reason == "connected":
                # TUN/маршруты иногда появляются через мгновение после
                # формального «running». Даём стеку шанс стабилизироваться.
                await asyncio.sleep(1.2)
                status = await asyncio.to_thread(lambda: self.xray_manager.status)
                if status != "running":
                    logger.info(
                        "Диагностика отменена: статус сменился на %s", status
                    )
                    return
            url = str(self.config.get("ping_url", DEFAULT_PING_URL))
            timeout = float(self.config.get("ping_timeout", 5))
            try:
                report = await asyncio.to_thread(
                    run_diagnostics,
                    self.xray_manager,
                    self.config,
                    probe_url=url,
                    probe_timeout=timeout,
                )
            except Exception as e:
                logger.error("Диагностика сети упала: %s", e, exc_info=True)
                return
            if gen != self._diagnostics_generation:
                return
            result = report.to_dict() if hasattr(report, "to_dict") else report
            if not isinstance(result, dict):
                logger.warning("Диагностика вернула неожиданный результат: %r", result)
                return
            self._last_diagnostics = result
            pids: dict[int, str] = {}
            for issue in result.get("issues", []):
                for proc in issue.get("processes") or []:
                    try:
                        pid = int(proc.get("pid"))
                    except (TypeError, ValueError):
                        continue
                    pids[pid] = str(proc.get("name") or "процесс")
                if issue.get("pid"):
                    try:
                        pids[int(issue["pid"])] = str(
                            issue.get("process_name") or "процесс"
                        )
                    except (TypeError, ValueError, KeyError):
                        pass
            self._diagnostics_pids = pids
            logger.info(
                "Диагностика сети: ok=%s traffic=%s issues=%d",
                result.get("ok"), result.get("traffic_ok"),
                len(result.get("issues") or []),
            )
            if result.get("issues") and self._is_hidden_to_tray:
                self._notify_user(
                    "Диагностика сети",
                    str(result.get("summary") or "Обнаружены проблемы с сетью"),
                )
            js = (
                "window.showDiagnostics && window.showDiagnostics("
                + json.dumps(result, ensure_ascii=False)
                + ");"
            )
            await self._push_js_safe(js)

    async def _handle_kill_conflict_process(self, pid) -> None:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            logger.warning("kill_conflict_process: плохой pid=%r", pid)
            return
        if pid_int not in self._diagnostics_pids:
            logger.warning(
                "kill_conflict_process: PID %s не найден в последней диагностике",
                pid_int,
            )
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError('Процесс не найден в результатах проверки');"
            )
            return
        logger.info(
            "Завершаю конфликтующий процесс %s (PID %s)",
            self._diagnostics_pids.get(pid_int), pid_int,
        )
        ok, detail = await asyncio.to_thread(kill_process, pid_int)
        if not ok:
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError("
                + json.dumps(f"Не удалось завершить процесс: {detail}", ensure_ascii=False)
                + ");"
            )
            return
        await self._run_diagnostics("after_kill")

    async def _handle_kill_conflict_processes(self, pids) -> None:
        if not isinstance(pids, list) or not pids:
            logger.warning("kill_conflict_processes: плохой список PID=%r", pids)
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError('Некорректный список процессов HAPP');"
            )
            return

        normalized = []
        invalid_pid = False
        for value in pids:
            if isinstance(value, bool):
                invalid_pid = True
                break
            try:
                pid = int(value)
            except (TypeError, ValueError):
                invalid_pid = True
                break
            if pid <= 0:
                invalid_pid = True
                break
            if pid not in normalized:
                normalized.append(pid)
        if invalid_pid:
            logger.warning("kill_conflict_processes: некорректный PID в %r", pids)
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError('Некорректный список процессов HAPP');"
            )
            return

        allowed_groups = []
        for issue in (self._last_diagnostics or {}).get("issues", []):
            if issue.get("code") != "tun_connection_refused":
                continue
            for item in issue.get("actions") or []:
                if item.get("action") != "kill_processes":
                    continue
                group = {
                    value for value in item.get("pids") or []
                    if isinstance(value, int) and not isinstance(value, bool)
                }
                if group:
                    allowed_groups.append(group)

        if (
            not normalized
            or set(normalized) not in allowed_groups
            or any(pid not in self._diagnostics_pids for pid in normalized)
        ):
            logger.warning(
                "kill_conflict_processes: PID не подтверждены последней диагностикой: %r",
                normalized,
            )
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError('Список процессов устарел — проверьте сеть снова');"
            )
            return

        failures = []
        for pid in normalized:
            ok, detail = await asyncio.to_thread(kill_process, pid)
            if not ok:
                failures.append(f"{self._diagnostics_pids.get(pid, pid)}: {detail}")

        await self._run_diagnostics("after_kill")
        if failures:
            message = "Не удалось полностью завершить HAPP: " + "; ".join(failures)
            logger.warning("%s", message)
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError("
                + json.dumps(message, ensure_ascii=False)
                + ");"
            )

    async def _handle_disable_conflict_interface(self, device) -> None:
        if not isinstance(device, str) or not device.strip():
            logger.warning("disable_conflict_interface: плохой device=%r", device)
            return
        device = device.strip()
        allowed = False
        for issue in (self._last_diagnostics or {}).get("issues", []):
            for item in issue.get("actions") or []:
                if (
                    item.get("action") == "disable_interface"
                    and str(item.get("device") or "").lower() == device.lower()
                ):
                    allowed = True
                    break
            if allowed:
                break
        if not allowed:
            logger.warning(
                "disable_conflict_interface: устройство %s не найдено в диагностике",
                device,
            )
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError('Устройство не найдено в результатах проверки');"
            )
            return
        logger.info("Отключаю конфликтующий интерфейс %s", device)
        ok, detail = await asyncio.to_thread(disable_interface, device)
        if not ok:
            await self._push_js_safe(
                "window.showDiagnosticsError && "
                "window.showDiagnosticsError("
                + json.dumps(f"Не удалось отключить интерфейс: {detail}", ensure_ascii=False)
                + ");"
            )
            return
        # После отключения интерфейса маршруты и NDIS-стек нужно пересобрать:
        # без перезапуска Xray соединение остаётся заблокированным.
        await self._restart_xray_after_interface_removal()
        await self._run_diagnostics("after_disable_interface")

    async def _restart_xray_after_interface_removal(self) -> None:
        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if not running:
            return
        record = self._get_active_record()
        if record is None or record["kind"] != "xray":
            return
        try:
            async with self._restart_lock:
                logger.info("Перезапуск Xray после отключения конфликтующего интерфейса")
                await self.xray_manager.restart(record["raw"])
        except Exception as e:
            logger.error(
                "Перезапуск после отключения интерфейса упал: %s", e, exc_info=True
            )

    async def _handle_open_url(self, url) -> None:
        if not isinstance(url, str):
            return
        url = url.strip()
        # Открываем только отчёты в нашем репозитории — не даём мосту
        # превратиться в универсальный «открой любую ссылку».
        if not url.startswith("https://github.com/ADSFAL-US/Obxod-Box"):
            logger.warning("open_url: отклонён URL %r", url)
            return
        if is_mobile():
            try:
                from java import jclass  # type: ignore

                context = jclass("org.beeware.android.MainActivity").singletonThis
                intent = jclass("android.content.Intent")(
                    jclass("android.content.Intent").ACTION_VIEW
                )
                intent.setData(jclass("android.net.Uri").parse(url))
                context.startActivity(intent)
            except Exception as e:
                logger.warning("open_url failed: %s", e)
            return
        try:
            await asyncio.to_thread(webbrowser.open, url)
        except Exception as e:
            logger.warning("open_url failed: %s", e)

    # ------------------------------------------------------------------
    # Настройки
    # ------------------------------------------------------------------
    async def _handle_update_setting(self, key, value) -> None:
        validator = self._setting_validators.get(key)
        if validator is None:
            logger.warning("Неизвестная настройка: %r", key)
            return
        try:
            if not validator(value):
                logger.warning("Невалидное значение %s=%r", key, value)
                return
        except Exception as e:
            logger.warning("Ошибка валидации %s=%r: %s", key, value, e)
            return

        self.config.set(key, value)
        self.config.save()
        logger.info("Настройка обновлена: %s = %r", key, value)

        await self._apply_setting_runtime(key, value)

    async def _apply_setting_runtime(self, key: str, value) -> None:
        if key == "xray_loglevel":
            self.xray_manager.set_loglevel(value)
        elif key == "xray_log_rotate_minutes":
            self.xray_manager.set_log_rotate_minutes(int(value))
        elif key == "xray_log_enabled":
            if not value:
                self.xray_manager._remove_log_files()
            else:
                await self._show_notice(
                    "Включён лог ядра: в нём остаются адреса соединений. "
                    "Не оставляйте его включённым без необходимости."
                )
        elif key == "runtime_config_dump_enabled":
            if not value:
                try:
                    (self.xray_manager.logs_dir / RUNTIME_CONFIG_DUMP).unlink(missing_ok=True)
                except OSError as e:
                    logger.debug("runtime dump remove: %s", e)
            else:
                await self._show_notice(
                    "Включён дамп активного конфига: файл last-runtime-config.json "
                    "будет лежать в логах. Не оставляйте его включённым без необходимости."
                )
        elif key == "routing_set":
            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if running:
                asyncio.create_task(self._restart_xray_after_routing_change())
        elif key == "routing_enabled":
            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if running:
                asyncio.create_task(self._restart_xray_after_routing_change())
        elif key == "notification_design":
            await self._push_settings()
            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if running:
                asyncio.create_task(self._restart_xray_after_routing_change())
        elif key in ("autostart_enabled", "autostart_background"):
            await self._sync_autostart()
        elif key == "subscription_auto_update_enabled":
            if value:
                self._start_subscription_auto_update()
            else:
                await self._stop_subscription_auto_update()
        elif key == "autoconnect_enabled":
            # Включили галочку — даём автоподключению шанс на ближайшем UP.
            self._autoconnect_pending = bool(value)
        elif key == "network_watch_interval":
            self._network_watcher.interval = float(value)
            logger.info("NetworkWatcher interval → %s c", value)
        elif key == "network_watch_enabled":
            if value:
                self._network_watcher.start(self._handle_network_event)
                logger.info("NetworkWatcher запущен из настроек")
            else:
                await self._network_watcher.stop()
                logger.info("NetworkWatcher остановлен из настроек")
                running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
                if self._network_ok and not running:
                    await self._push_xray_status(
                        "stopped", "Нажмите на куб для подключения"
                    )
        elif key == "debug_enabled":
            if value:
                self._start_debug_server()
            else:
                self._stop_debug_server()
        elif key == "debug_port":
            self._stop_debug_server()
            if self.config.get("debug_enabled", True):
                self._start_debug_server()

    async def _push_settings(self) -> None:
        payload = {
            "xray_loglevel":                   self.config.get("xray_loglevel", "warning"),
            "xray_log_rotate_minutes":         self.config.get("xray_log_rotate_minutes", 10),
            "xray_log_enabled":                bool(self.config.get("xray_log_enabled", False)),
            "runtime_config_dump_enabled":     bool(self.config.get("runtime_config_dump_enabled", False)),
            "network_watch_enabled":           bool(self.config.get("network_watch_enabled", True)),
            "network_watch_interval":          self.config.get("network_watch_interval", 2),
            "network_auto_reconnect":          bool(self.config.get("network_auto_reconnect", True)),
            "network_restart_on_iface_change": bool(self.config.get("network_restart_on_iface_change", True)),
            "ping_url":                        self.config.get("ping_url", DEFAULT_PING_URL),
            "ping_timeout":                    self.config.get("ping_timeout", 5),
            "ping_concurrency":                self.config.get("ping_concurrency", 8),
            "ping_method":                     self.config.get("ping_method", "http"),
            "ping_measure":                    self.config.get("ping_measure", "response"),
            "ping_aggregate":                  self.config.get("ping_aggregate", "median"),
            "ping_warmup":                     bool(self.config.get("ping_warmup", True)),
            "ping_warmup_count":               self.config.get("ping_warmup_count", 3),
            "ping_samples":                    self.config.get("ping_samples", 5),
            "ping_green_ms":                   self.config.get("ping_green_ms", 50),
            "ping_green_jitter_ms":            self.config.get("ping_green_jitter_ms", 20),
            "proxy_auth_enabled":              bool(self.config.get("proxy_auth_enabled", True)),
            "proxy_listen":                    self.config.get("proxy_listen", "127.0.0.1"),
            "proxy_username":                  self.config.get("proxy_username", "obxod"),
            "proxy_password":                  self.config.get("proxy_password", ""),
            "proxy_port":                      self.xray_manager.proxy_port,
            "routing_set":                     self.config.get("routing_set"),
            "routing_enabled":                 bool(self.config.get("routing_enabled", True)),
            "notification_design":             notification_design.active_name(self.config),
            "notification_designs":            notification_design.list_designs(),
            "notification_icons":              notification_design.ICONS,
            "notification_stats_catalog":      notification_design.xray_stats.STATS_CATALOG,
            "auto_update_enabled":             bool(self.config.get("auto_update_enabled", True)),
            "autostart_enabled":               bool(self.config.get("autostart_enabled", False)),
            "autostart_actual":                self._autostart_actual,
            "autostart_background":            bool(self.config.get("autostart_background", True)),
            "autoconnect_enabled":             bool(self.config.get("autoconnect_enabled", False)),
            "subscription_auto_update_enabled": bool(
                self.config.get("subscription_auto_update_enabled", True)
            ),
            "ping_on_startup":                 bool(self.config.get("ping_on_startup", False)),
            "ping_after_subscription_update":  bool(
                self.config.get("ping_after_subscription_update", False)
            ),
            "autostart_supported":             supports_autostart(),
            "core_switch_supported":           supports_core_switch(),
            "tun_supported":                   supports_tun(),
            "debug_enabled":                   bool(self.config.get("debug_enabled", True)),
            "debug_port":                      int(self.config.get("debug_port", debug_server.DEFAULT_PORT)),
            "debug_grants":                    self._debug_list_grants(),
            "debug_sessions":                  self._debug_list_sessions(),
            "debug_lan_ip":                    local_ipv4(),
        }
        if sys.platform == "win32":
            js = "window.setSettings(" + json.dumps(payload, ensure_ascii=True) + ");"
            await self._push_js_safe(js)
        else:
            self._queue_js_state("settings", payload)
        await self._push_core_info()

    # ------------------------------------------------------------------
    # Автозапуск
    # ------------------------------------------------------------------
    async def _sync_autostart(self) -> None:
        import autostart

        if not self.config.get("autostart_enabled", False):
            ok = await asyncio.to_thread(autostart.disable)
            if not ok:
                logger.warning("Не удалось снять автозапуск")
            self._autostart_actual = False
            await self._push_settings()
            return
        background = bool(self.config.get("autostart_background", True))
        ok = await asyncio.to_thread(autostart.sync, background)
        if not ok:
            logger.warning("Не удалось включить автозапуск")
            self.config.set("autostart_enabled", False)
            self.config.save()
        self._autostart_actual = await asyncio.to_thread(autostart.is_enabled)
        await self._push_settings()

    # ------------------------------------------------------------------
    # Версия ядра
    # ------------------------------------------------------------------
    async def _push_core_info(self) -> None:
        from net_utils import (
            RECOMMENDED_XRAY_VERSION,
            SUPPORTED_XRAY_VERSIONS,
            XRAY_RELEASES,
        )

        if is_mobile():
            installed = await asyncio.to_thread(self.xray_manager.get_core_version)
            payload = {
                "installed": installed,
                "selected": installed,
                "supported": [],
                "recommended": RECOMMENDED_XRAY_VERSION,
                "releases": [],
                "explicit": False,
                "core_switch_supported": False,
            }
            self._queue_js_state("core_info", payload)
            return

        installed = await asyncio.to_thread(self.xray_manager.get_core_version)
        payload = {
            "installed": installed,
            "selected": self.config.get("xray_version") or RECOMMENDED_XRAY_VERSION,
            "supported": list(SUPPORTED_XRAY_VERSIONS),
            "recommended": RECOMMENDED_XRAY_VERSION,
            "releases": [list(r) for r in XRAY_RELEASES],
            "explicit": bool(self.config.get("xray_version_explicit", False)),
            "core_switch_supported": supports_core_switch(),
        }
        if sys.platform == "win32":
            await self._push_js_safe(
                "window.setCoreInfo && window.setCoreInfo("
                + json.dumps(payload, ensure_ascii=False)
                + ");"
            )
        else:
            self._queue_js_state("core_info", payload)

    async def _handle_set_core_version(self, version) -> None:
        from net_utils import XRAY_RELEASES

        if not isinstance(version, str) or not version.strip():
            logger.warning("set_core_version: плохая версия %r", version)
            return
        version = version.strip()
        known = {v for v, _ in XRAY_RELEASES}
        if version not in known:
            logger.warning("set_core_version: неизвестная версия %r", version)
            return

        await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(true);")
        try:
            await asyncio.to_thread(self.xray_manager.set_core_version, version)
            # set_core_version останавливает Xray: иначе бинарь занят и
            # подменить его нельзя. Сбрасываем намерение, чтобы сетевой
            # watcher не поднял ядро со старым конфигом сам.
            self._want_xray_running = False
            self.config.set("xray_version_explicit", True)
            self.config.save()
            await self._push_core_info()
            await self._push_js_safe(
                "window.showRestartRequired && window.showRestartRequired();"
            )
        except Exception as e:
            logger.error("Смена версии ядра упала: %s", e, exc_info=True)
            await self._push_js_safe(
                "window.showCoreError && window.showCoreError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
        finally:
            await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(false);")

    async def _handle_reset_core_version(self) -> None:
        from net_utils import RECOMMENDED_XRAY_VERSION

        await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(true);")
        try:
            await asyncio.to_thread(
                self.xray_manager.set_core_version, RECOMMENDED_XRAY_VERSION
            )
            self._want_xray_running = False
            self.config.set("xray_version_explicit", False)
            self.config.save()
            await self._push_core_info()
            await self._push_js_safe(
                "window.showRestartRequired && window.showRestartRequired();"
            )
        except Exception as e:
            logger.error("Возврат рекомендуемой версии упал: %s", e, exc_info=True)
            await self._push_js_safe(
                "window.showCoreError && window.showCoreError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
        finally:
            await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(false);")

    async def _handle_resolve_core_choice(self, choice) -> None:
        from net_utils import RECOMMENDED_XRAY_VERSION

        pending = self.config.get("xray_version_pending_choice")
        if not isinstance(pending, dict):
            logger.info("resolve_core_choice: отложенного выбора нет")
            return
        current = pending.get("current")
        recommended = pending.get("recommended") or RECOMMENDED_XRAY_VERSION

        if choice == "keep" and current:
            version = str(current)
            explicit = True
        else:
            version = str(recommended)
            explicit = False

        self.config.set("xray_version", version)
        self.config.set("xray_version_explicit", explicit)
        self.config.set("xray_version_pending_choice", None)
        self.config.save()
        logger.info("Отложенный выбор версии ядра: %s (explicit=%s)", version, explicit)

        try:
            # Подмена бинаря на Windows невозможна, пока он запущен.
            if await asyncio.to_thread(lambda: self.xray_manager.is_running):
                await asyncio.to_thread(self.xray_manager.stop)
                self._want_xray_running = False
            await asyncio.to_thread(self.xray_manager.ensure_xray_exe)
        except Exception as e:
            logger.error("Не удалось поставить выбранное ядро: %s", e, exc_info=True)
            await self._push_js_safe(
                "window.showCoreError && window.showCoreError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
        await self._push_core_info()
        await self._push_js_safe(
            "window.showRestartRequired && window.showRestartRequired();"
        )

    async def _handle_update_geofiles(self) -> None:
        await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(true);")
        try:
            await asyncio.to_thread(self.xray_manager.update_geofiles)
            # update_geofiles останавливает Xray — снимаем намерение, чтобы
            # watcher не поднял его со старыми geo-файлами.
            self._want_xray_running = False
            await self._push_js_safe(
                "window.showRestartRequired && window.showRestartRequired();"
            )
        except Exception as e:
            logger.error("Обновление geo-файлов упало: %s", e, exc_info=True)
            await self._push_js_safe(
                "window.showCoreError && window.showCoreError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
        finally:
            await self._push_js_safe("window.setCoreBusy && window.setCoreBusy(false);")

    async def _handle_restart_app(self) -> None:
        import app_restart

        logger.info("Перезапуск клиента по запросу из UI")
        self.prepare_for_exit()
        if is_mobile():
            # os._exit(0) не даёт atexit/daemon-потокам доработать: на
            # Android перезапуск процесса оставил бы TUN и ядро сиротами.
            try:
                await asyncio.to_thread(self.xray_manager.stop)
            except Exception as e:
                logger.debug("restart_app: stop core: %s", e)
            try:
                android_vpn.stop_service()
            except Exception as e:
                logger.debug("restart_app: stop service: %s", e)
        await asyncio.to_thread(app_restart.restart_app, True)

    # ------------------------------------------------------------------
    # Лог и активный конфиг ядра
    # ------------------------------------------------------------------
    _LOG_CHUNK_BYTES = 64 * 1024

    def _read_log_chunk(self, before_bytes: int, limit: int) -> dict:
        from runtime_utils import read_log_chunk

        return read_log_chunk(
            self.xray_manager.log_file, before_bytes, limit, self._LOG_CHUNK_BYTES
        )

    def _read_log_tail(self, since_size: int) -> dict:
        from runtime_utils import read_log_tail

        return read_log_tail(self.xray_manager.log_file, since_size)

    def _runtime_config_payload(self) -> dict:
        runtime = self.xray_manager.runtime_config
        if runtime:
            return runtime
        path = self.xray_manager.logs_dir / RUNTIME_CONFIG_DUMP
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.debug("runtime config dump: %s", e)
            return {}

    async def _handle_get_runtime_config(self) -> None:
        payload = await asyncio.to_thread(self._runtime_config_payload)
        await self._push_js_safe(
            "window.setRuntimeConfig && window.setRuntimeConfig("
            + json.dumps(payload, ensure_ascii=False)
            + ");"
        )

    async def _handle_get_xray_log(self, msg: dict) -> None:
        try:
            before = int(msg.get("before_bytes") or 0)
        except (TypeError, ValueError):
            before = 0
        try:
            limit = int(msg.get("limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(500, limit))
        result = await asyncio.to_thread(self._read_log_chunk, before, limit)
        await self._push_js_safe(
            "window.appendXrayLog && window.appendXrayLog("
            + json.dumps(result, ensure_ascii=False)
            + ");"
        )

    async def _handle_get_xray_log_tail(self, msg: dict) -> None:
        try:
            since = int(msg.get("since_size") or 0)
        except (TypeError, ValueError):
            since = 0
        result = await asyncio.to_thread(self._read_log_tail, since)
        await self._push_js_safe(
            "window.appendXrayLogTail && window.appendXrayLogTail("
            + json.dumps(result, ensure_ascii=False)
            + ");"
        )

    # ------------------------------------------------------------------
    # Пресеты маршрутизации
    # ------------------------------------------------------------------
    def _routing_dir(self) -> Path:
        return app_paths.routing_dir()

    def _list_routing_sets(self) -> list[dict]:
        from net_utils import list_routing_sets
        return list_routing_sets(self._routing_dir())

    async def _push_routing_sets(self) -> None:
        sets = await asyncio.to_thread(self._list_routing_sets)
        active = self.config.get("routing_set")
        if active and not any(s["name"] == active for s in sets):
            logger.warning("Активный пресет %r не найден, сбрасываю", active)
            active = None
            self.config.set("routing_set", None)
            self.config.save()
        data = {"sets": sets, "active": active}
        logger.info("push routing sets: %d, active=%r", len(sets), active)
        if sys.platform == "win32":
            payload = json.dumps(data, ensure_ascii=True)
            js = (
                "(function(){try{var d=" + payload + ";"
                "if(window.setRoutingSets)window.setRoutingSets(d.sets,d.active);}"
                "catch(e){console.error(e);}return true;})()"
            )
            await self._push_js_safe(js)
        else:
            self._queue_js_state("routing", data)

    # ------------------------------------------------------------------
    # Дизайны уведомления VPN
    # ------------------------------------------------------------------
    async def _handle_notification_design_save(self, msg: dict) -> None:
        name = str(msg.get("name") or "").strip()
        design = msg.get("design")
        if not name or not isinstance(design, dict):
            logger.warning("notification_design_save: нет name/design")
            return
        try:
            saved = await asyncio.to_thread(
                notification_design.save_design, name, design
            )
        except Exception as e:
            logger.warning("notification_design_save: %s", e)
            await self._push_js_safe(
                "window.showNotice && window.showNotice("
                + json.dumps(f"Не удалось сохранить дизайн: {e}", ensure_ascii=False)
                + ");"
            )
            return
        self.config.set("notification_design", saved["name"])
        self.config.save()
        await self._push_settings()

    async def _handle_notification_design_delete(self, name) -> None:
        try:
            await asyncio.to_thread(notification_design.delete_design, str(name or ""))
        except Exception as e:
            logger.warning("notification_design_delete: %s", e)
            return
        if self.config.get("notification_design") == name:
            self.config.set("notification_design", notification_design.DEFAULT_NAME)
            self.config.save()
        await self._push_settings()

    async def _handle_notification_design_select(self, name) -> None:
        safe = notification_design.safe_name(str(name or ""))
        if not notification_design.design_path(safe).is_file():
            logger.warning("notification_design_select: нет дизайна %r", safe)
            return
        self.config.set("notification_design", safe)
        self.config.save()
        await self._push_settings()

    async def _handle_iface_import(self) -> None:
        try:
            content = await iface_io.pick_open_text(
                self.app, self.window, title="Импорт конфига интерфейса"
            )
        except Exception as e:
            logger.warning("iface_import: %s", e)
            await self._show_notice(f"Не удалось открыть файл: {e}")
            return
        if content is None:
            return
        try:
            data = json.loads(content)
            if not isinstance(data, dict):
                raise ValueError("ожидается JSON-объект")
            kind = str(data.get("type") or "").strip()
            if kind != "notification":
                raise ValueError("неизвестный тип конфига")
            name = str(data.get("name") or "").strip()
            if not name:
                raise ValueError("в конфиге нет поля name")
            saved = await asyncio.to_thread(
                notification_design.save_design, name, data
            )
        except Exception as e:
            logger.warning("iface_import: %s", e)
            await self._show_notice(f"Не удалось импортировать конфиг: {e}")
            return
        self.config.set("notification_design", saved["name"])
        self.config.save()
        await self._push_settings()

    async def _handle_iface_export(self, kind, name) -> None:
        if str(kind or "") != "notification":
            logger.warning("iface_export: неизвестный тип %r", kind)
            return
        try:
            design = await asyncio.to_thread(
                notification_design.read_design, str(name or "")
            )
        except Exception as e:
            logger.warning("iface_export: %s", e)
            await self._show_notice(f"Не удалось прочитать дизайн: {e}")
            return
        payload = json.dumps(design, ensure_ascii=False, indent=2) + "\n"
        filename = f"notify-design-{design['name']}.json"
        try:
            saved = await iface_io.pick_save_text(
                self.app, self.window, filename, payload,
                title="Экспорт конфига интерфейса",
            )
        except Exception as e:
            logger.warning("iface_export: %s", e)
            await self._show_notice(f"Не удалось сохранить файл: {e}")
            return
        if saved:
            logger.info("iface_export: сохранён %s", filename)

    # ------------------------------------------------------------------
    # Пинг всех конфигов
    # ------------------------------------------------------------------
    async def _handle_ping_all(self) -> None:
        if self._ping_lock.locked():
            logger.info("Пинг уже идёт — игнорирую")
            return
        async with self._ping_lock:
            await self._ping_all_locked()

    async def _ping_all_locked(self) -> None:
        records = list(self._loaded_configs)
        if not records:
            return

        self._ping_generation += 1
        gen = self._ping_generation

        url = str(self.config.get("ping_url", DEFAULT_PING_URL))
        timeout = float(self.config.get("ping_timeout", 5))
        concurrency = int(self.config.get("ping_concurrency", 8))
        concurrency = max(1, min(20, concurrency))
        ping_options = {
            "method": self.config.get("ping_method", "http"),
            "measure": self.config.get("ping_measure", "response"),
            "aggregate": self.config.get("ping_aggregate", "median"),
            "warmup": bool(self.config.get("ping_warmup", True)),
            "warmup_count": int(self.config.get("ping_warmup_count", 3)),
            "samples": int(self.config.get("ping_samples", 5)),
        }

        logger.info(
            "Ping: %d конфигов, url=%s, timeout=%.1fs, concurrency=%d, opts=%s",
            len(records), url, timeout, concurrency, ping_options,
        )

        await self._push_js_safe("window.setPingBusy(true); window.setPingReset();")

        sem = asyncio.Semaphore(concurrency)

        async def worker(index: int, record: dict) -> None:
            async with sem:
                if gen != self._ping_generation:
                    return
                result: dict | None
                if record.get("kind") != "xray" or not isinstance(record.get("raw"), dict):
                    result = None
                else:
                    try:
                        result = await asyncio.to_thread(
                            self.xray_manager.ping_config_sync,
                            record["raw"], url, timeout, ping_options,
                        )
                    except Exception as e:
                        logger.info("Ping [%d] '%s' failed: %s",
                                    index, record["meta"].get("name"), e)
                        result = None

                if gen != self._ping_generation:
                    return
                await self._push_js_safe(
                    f"window.setPingResult({index}, {json.dumps(result)});"
                )

        try:
            await asyncio.gather(
                *(worker(i, r) for i, r in enumerate(records)),
                return_exceptions=True,
            )
        finally:
            if gen == self._ping_generation:
                await self._push_js_safe("window.setPingBusy(false);")

    # ------------------------------------------------------------------
    # Кнопка подключения (куб)
    # ------------------------------------------------------------------
    def _proxy_insecure_warning(self) -> str | None:
        """Предупреждение перед подключением, если прокси небезопасен."""
        if self.config.mode not in ("proxy", "both"):
            return None

        problems: list[str] = []
        if not bool(self.config.get("proxy_auth_enabled", True)):
            problems.append(
                "Прокси работает без логина и пароля — им может воспользоваться "
                "любой, кто видит порт."
            )
        if str(self.config.get("proxy_listen", "127.0.0.1")) == "0.0.0.0":
            problems.append(
                "Прокси слушает 0.0.0.0 и доступен другим устройствам в сети."
            )
        if not problems:
            return None
        return (
            " ".join(problems)
            + " Изменить это можно в настройках → Прокси. Подключиться всё равно?"
        )

    def _diagnostics_insecure_warning(self) -> str | None:
        """Предупреждение, если включены логи ядра или дамп конфига."""
        problems: list[str] = []
        if bool(self.config.get("xray_log_enabled", False)):
            problems.append(
                "Ведётся лог ядра: в нём остаются адреса соединений."
            )
        if bool(self.config.get("runtime_config_dump_enabled", False)):
            problems.append(
                "Сохраняется дамп активного конфига (last-runtime-config.json)."
            )
        if not problems:
            return None
        return (
            " ".join(problems)
            + " Это может раскрывать ваши соединения. Отключить можно в "
            "настройках → Ядро. Подключиться всё равно?"
        )

    async def _show_proxy_warning(self, message: str) -> None:
        js = (
            "window.showProxyWarning && window.showProxyWarning("
            + json.dumps(message, ensure_ascii=False)
            + ");"
        )
        await self._push_js_safe(js)

    async def _show_notice(self, message: str) -> None:
        js = (
            "window.showNotice && window.showNotice("
            + json.dumps(message, ensure_ascii=False)
            + ");"
        )
        await self._push_js_safe(js)

    @staticmethod
    def _config_insecure_warning(record: dict) -> str | None:
        """Предупреждение, если xdrive-конфиг идёт без шифрования.

        XDRIVE ходит в бакет, поэтому TLS тут ни при чём: байты внутри
        хранилища защищает VLESS ``encryption``. Без него трафик лежит
        открытым — предлагаем выбрать другой конфиг.
        """
        from net_utils import xdrive_encryption_missing

        raw = record.get("raw")
        if not isinstance(raw, dict):
            return None
        if not xdrive_encryption_missing(raw):
            return None
        return (
            "В этом конфиге XDRIVE нет шифрования на уровне транспорта: "
            "трафик внутри бакета не защищён. Лучше выбрать другой конфиг, "
            "если это возможно. Подключиться всё равно?"
        )

    async def _handle_regenerate_proxy_password(self) -> None:
        self.config.regenerate_proxy_password()
        logger.info("Сгенерирован новый пароль прокси")
        await self._push_settings()

    async def _handle_toggle_connection(self, force_insecure: bool = False) -> None:
        if self._toggle_lock.locked():
            return
        async with self._toggle_lock, self._vpn_lock:
            try:
                if self._core_error:
                    await self._push_xray_status("error", self._core_error)
                    return
                running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
                if running:
                    logger.info("Toggle: останавливаю Xray")
                    self._want_xray_running = False
                    await asyncio.to_thread(self.xray_manager.stop)
                    if is_mobile():
                        # Полное отключение: гасим сервис и уведомление.
                        # Пауза — отдельная кнопка в уведомлении, она сервис
                        # оставляет живым.
                        android_vpn.stop_service()
                        self._stop_vpn_notifications()
                    else:
                        self._stop_vpn_notifications()
                    return

                record = self._get_active_record()
                if record is None:
                    logger.warning("Toggle: нет выбранного конфига")
                    await self._push_xray_status("error", "Сначала выберите конфиг")
                    return

                if record["kind"] != "xray":
                    logger.warning("Toggle: выбран link-конфиг")
                    await self._push_xray_status(
                        "error", "Link-конфиг ещё не поддерживается"
                    )
                    return

                if not self._network_ok:
                    self._want_xray_running = True
                    self.xray_manager.set_network_down()
                    return

                if not force_insecure:
                    warning = self._proxy_insecure_warning()
                    if warning:
                        logger.info("Toggle: показано предупреждение о прокси")
                        await self._show_proxy_warning(warning)
                        return
                    config_warning = self._config_insecure_warning(record)
                    if config_warning:
                        logger.info("Toggle: показано предупреждение о конфиге")
                        await self._show_proxy_warning(config_warning)
                        return
                    diag_warning = self._diagnostics_insecure_warning()
                    if diag_warning:
                        logger.info("Toggle: показано предупреждение о диагностике")
                        await self._show_proxy_warning(diag_warning)
                        return

                logger.info("Toggle: запускаю Xray с конфигом id=%s", record["id"])
                self._want_xray_running = True
                if is_mobile() and self.config.mode in ("tun", "both"):
                    if not await self._prepare_vpn():
                        self._want_xray_running = False
                        await self._push_xray_status(
                            "error", "Нет разрешения на VPN — подключение отменено"
                        )
                        return
                await asyncio.to_thread(self.xray_manager.start, record["raw"])
                self._start_vpn_notifications()
                # Порт прокси мог измениться (занят другим клиентом) —
                # обновляем подсказку в настройках.
                await self._push_settings()
                await self._maybe_show_star_prompt()

            except Exception as e:
                logger.error("Toggle error: %s", e, exc_info=True)
                if is_mobile():
                    # Сервис не убиваем: уведомление должно остаться, чтобы
                    # юзер мог повторить попытку одним тапом.
                    android_vpn.release_tun()
                    android_vpn.set_state_text("")
                await self._push_xray_status("error", str(e))
            finally:
                # Кнопки блокируются оптимистичным кликом — снимаем всегда,
                # иначе UI остаётся в «Подключение...» навсегда.
                await self._release_ui_busy()

    async def _vpn_notification_loop(self) -> None:
        """Обновляет уведомление VPN и обслуживает кнопки уведомления.

        Кнопки «Пауза»/«Продолжить»/«Отключить» только выставляют отметку
        времени в сервисе — ядро и TUN переключает эта петля, потому что
        Java-сервис не умеет управлять процессом Xray.
        """
        handled_pause_at = 0
        handled_resume_at = 0
        handled_stop_at = 0
        prev_up = prev_down = 0
        prev_t = time.monotonic()
        speed_up = speed_down = 0.0
        # Пинг активного туннеля для уведомления: редко, чтобы не спамить
        # NotificationManager и не жечь батарею/трафик.
        last_active_ping_at = 0.0
        active_ping_interval = 20.0
        active_ping_ms = ""
        active_jitter_ms = ""
        while True:
            try:
                pause_at = android_vpn.pause_requested_at()
                resume_at = android_vpn.resume_requested_at()
                stop_at = android_vpn.stop_requested_at()
                running = await asyncio.to_thread(lambda: self.xray_manager.is_running)

                if stop_at and stop_at != handled_stop_at:
                    # «Отключить» из уведомления: полное отключение — гасим
                    # ядро, TUN и сервис (сервис уже остановлен Java-стороной).
                    async with self._vpn_lock:
                        handled_stop_at = stop_at
                        handled_pause_at = 0
                        handled_resume_at = 0
                        self._want_xray_running = False
                        if running:
                            logger.info("VPN: отключение из уведомления")
                            await asyncio.to_thread(self.xray_manager.stop)
                            running = False
                        android_vpn.release_tun()
                        android_vpn.set_state_text("")
                        await self._push_xray_status("stopped", "Отключено")
                    prev_up = prev_down = 0
                    speed_up = speed_down = 0.0
                    return

                if pause_at and pause_at != handled_pause_at:
                    async with self._vpn_lock:
                        handled_pause_at = pause_at
                        handled_resume_at = 0
                        if running:
                            logger.info("VPN: пауза — останавливаю ядро и снимаю TUN")
                            await asyncio.to_thread(self.xray_manager.stop)
                            running = False
                        # TUN без читателя копит пакеты и вешает соединения.
                        android_vpn.release_tun()
                        self.xray_manager.set_status_paused()
                        await self._push_xray_status("paused", "Пауза")
                    speed_up = speed_down = 0.0
                elif resume_at and resume_at != handled_resume_at:
                    async with self._vpn_lock:
                        handled_resume_at = resume_at
                        handled_pause_at = 0
                        if not running and self._want_xray_running:
                            record = self._get_active_record()
                            if record is not None:
                                logger.info("VPN: продолжаю — поднимаю TUN и ядро")
                                android_vpn.set_state_text("Подключение...")
                                if await self._prepare_vpn():
                                    await asyncio.to_thread(
                                        self.xray_manager.start, record["raw"]
                                    )
                                    running = True
                                android_vpn.set_state_text("")
                                prev_up = prev_down = 0
                                prev_t = time.monotonic()

                if not running and not self._want_xray_running:
                    # Сервис жив и TUN только что создан кнопкой в
                    # уведомлении — значит юзер хочет подключиться.
                    if android_vpn.is_established():
                        async with self._vpn_lock:
                            record = self._get_active_record()
                            if record is not None:
                                logger.info("VPN: подключение из уведомления")
                                self._want_xray_running = True
                                android_vpn.set_state_text("Подключение...")
                                try:
                                    await asyncio.to_thread(
                                        self.xray_manager.start, record["raw"]
                                    )
                                    running = True
                                except Exception as e:
                                    logger.error("VPN: старт из уведомления: %s", e)
                                    android_vpn.release_tun()
                                    await self._push_xray_status("error", str(e))
                                android_vpn.set_state_text("")
                                prev_up = prev_down = 0
                                prev_t = time.monotonic()
                    if not running and not self._want_xray_running:
                        if not android_vpn.is_alive():
                            # Сервис умер, а ядро могло остаться — снимаем
                            # TUN и сообщаем об ошибке, а не выходим молча.
                            logger.warning("VPN: сервис умер — снимаю TUN")
                            android_vpn.release_tun()
                            await self._push_xray_status(
                                "error", "VPN-сервис остановлен системой"
                            )
                            return
                        await asyncio.sleep(1.0)
                        continue

                record = self._get_active_record()
                name = (record or {}).get("meta", {}).get("name") or "Obxod-BOX"
                # statsquery — fork+exec бинарника; раз в 2 с достаточно,
                # чтобы не подвешивать цикл уведомлений.
                now = time.monotonic()
                if now - prev_t >= 2.0:
                    up, down = await asyncio.to_thread(self.xray_manager.query_traffic)
                    dt = now - prev_t
                    if dt > 0.2:
                        # Счётчики ядра — накопительные за сессию. Скорость
                        # считаем по дельте, иначе в уведомлении «объём» выдают
                        # за «скорость».
                        if up >= prev_up and down >= prev_down:
                            speed_up = (up - prev_up) / dt
                            speed_down = (down - prev_down) / dt
                        else:
                            speed_up = speed_down = 0.0
                        prev_up, prev_down = up, down
                        prev_t = now
                    design = notification_design.active_design(self.config)
                    state_text = (
                        "Пауза" if await android_vpn.is_paused()
                        else ("Подключено" if running else "Отключено")
                    )
                    enabled = notification_design.xray_stats.enabled_ids(
                        design.get("stats")
                    )
                    extra_stats = await asyncio.to_thread(
                        self.xray_manager.query_stats, enabled
                    )
                    extra = {
                        "inbound_up": notification_design.format_bytes(
                            extra_stats.get("inbound_up", up)
                        ),
                        "inbound_down": notification_design.format_bytes(
                            extra_stats.get("inbound_down", down)
                        ),
                        "proxy_up": notification_design.format_bytes(
                            extra_stats.get("proxy_up", 0)
                        ),
                        "proxy_down": notification_design.format_bytes(
                            extra_stats.get("proxy_down", 0)
                        ),
                        "outbound_up": notification_design.format_bytes(
                            extra_stats.get("outbound_up", 0)
                        ),
                        "outbound_down": notification_design.format_bytes(
                            extra_stats.get("outbound_down", 0)
                        ),
                        "user_up": notification_design.format_bytes(
                            extra_stats.get("user_up", 0)
                        ),
                        "user_down": notification_design.format_bytes(
                            extra_stats.get("user_down", 0)
                        ),
                        "online_users": str(extra_stats.get("online_users", 0)),
                        "system": str(extra_stats.get("system", 0)),
                    }
                    # {ping}/{jitter}/{latency} — только на безлимитных сетях
                    # и только если плейсхолдеры реально используются в шаблоне.
                    if "latency" in enabled and running:
                        metered = await asyncio.to_thread(android_vpn.is_metered)
                        if metered is True:
                            # Лимитная сеть: не открываем соединение, чистим поля.
                            self.xray_manager.active_pinger.reset()
                            active_ping_ms = ""
                            active_jitter_ms = ""
                        else:
                            if now - last_active_ping_at >= active_ping_interval:
                                last_active_ping_at = now
                                url = str(
                                    self.config.get("ping_url", DEFAULT_PING_URL)
                                )
                                timeout = float(self.config.get("ping_timeout", 5) or 5)
                                auth_header = ""
                                if bool(self.config.get("proxy_auth_enabled", True)):
                                    user = str(
                                        self.config.get("proxy_username", "obxod")
                                    )
                                    pwd = str(self.config.get("proxy_password", ""))
                                    if user and pwd:
                                        from xray_manager import _proxy_auth_header
                                        auth_header = _proxy_auth_header(user, pwd)
                                port = int(self.xray_manager.proxy_port)
                                def _do_measure():
                                    self.xray_manager.active_pinger.configure(
                                        port, url, timeout, auth_header
                                    )
                                    return self.xray_manager.active_pinger.measure()
                                result = await asyncio.to_thread(_do_measure)
                                if result:
                                    active_ping_ms = str(result.get("ms", ""))
                                    jitter = result.get("jitter")
                                    if isinstance(jitter, (int, float)):
                                        active_jitter_ms = str(int(round(jitter)))
                                    else:
                                        active_jitter_ms = ""
                            # Иначе оставляем предыдущие значения.
                    else:
                        if not running:
                            self.xray_manager.active_pinger.reset()
                            active_ping_ms = ""
                            active_jitter_ms = ""
                    extra["ping"] = active_ping_ms
                    extra["jitter"] = active_jitter_ms
                    extra["latency"] = (
                        f"{active_ping_ms} ms" if active_ping_ms else ""
                    )
                    rendered = notification_design.render(
                        design, name, state_text,
                        int(speed_down), int(speed_up), down, up,
                        extra=extra,
                    )
                    stats_mask = ",".join(enabled)
                    android_vpn.update_notification(
                        rendered["title"], up, down, int(speed_up), int(speed_down),
                        content=rendered["content"],
                        subtext=rendered["subtext"],
                        body=rendered["body"],
                        icon=rendered["icon"],
                        show_pause=rendered["show_pause"],
                        show_disconnect=rendered["show_disconnect"],
                        stats=stats_mask,
                    )
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.debug("vpn notification: %s", e)
            await asyncio.sleep(1.0)

    def _start_vpn_notifications(self) -> None:
        if not is_mobile():
            return
        task = self._vpn_notify_task
        if task is not None and not task.done():
            return
        try:
            self._vpn_notify_task = asyncio.create_task(self._vpn_notification_loop())
        except RuntimeError:
            self._vpn_notify_task = None

    def _stop_vpn_notifications(self) -> None:
        task = self._vpn_notify_task
        self._vpn_notify_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _prepare_vpn(self) -> bool:
        """Готовит VpnService: разрешение системы + запуск сервиса с TUN.

        Вызывается только под self._vpn_lock (тоггл, уведомления, сеть).
        """
        if not is_mobile():
            return True
        if not await android_vpn.ensure_prepared(self.app):
            logger.warning("VPN: пользователь не дал разрешение")
            return False
        await android_vpn.ensure_notifications(self.app)
        if not android_vpn.start_service():
            return False
        fd = await android_vpn.wait_for_fd()
        if fd < 0:
            logger.warning("VPN: сервис не создал TUN")
            return False
        logger.info("VPN: TUN готов (fd=%d)", fd)
        return True

    def _get_active_record(self) -> dict | None:
        idx = self.config.get("active_config_id")
        if not idx:
            return None
        for r in self._loaded_configs:
            if r["id"] == idx:
                return r
        return None

    async def _try_autoconnect(self) -> bool:
        """Одноразовое автоподключение при первом появлении сети.

        True — подключение инициировано (вызывающий не должен сразу
        перезапускать Xray: он только что стартовал).
        """
        if not self._autoconnect_pending:
            return False
        self._autoconnect_pending = False

        if self._want_xray_running:
            return False
        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if running:
            return False

        record = self._get_active_record()
        if record is None:
            logger.info("Автоподключение: нет активного конфига")
            return False

        if self.config.mode in ("tun", "both") and not is_admin() and not is_mobile():
            logger.warning("Автоподключение невозможно: TUN требует прав администратора")
            self._notify_user(
                "Автоподключение",
                "TUN-режим требует прав администратора — подключитесь вручную",
            )
            return False

        logger.info("Автоподключение: подключаюсь")
        await self._handle_toggle_connection(force_insecure=True)
        return True

    # ------------------------------------------------------------------
    # Сетевые события
    # ------------------------------------------------------------------
    async def _handle_network_event(self, event: NetworkEvent, state: NetworkState) -> None:
        if not self.config.get("network_watch_enabled", True):
            return

        logger.info(
            "Network event: %s (iface=%r up=%s, want_xray=%s)",
            event.value, state.iface, state.is_up, self._want_xray_running,
        )

        if event == NetworkEvent.DOWN:
            self._network_ok = False
            if is_mobile():
                # TUN не трогаем: интерфейс должен жить, иначе приложение
                # останется без сети даже после её возврата. Ядро тоже не
                # гасим — переподключим его на UP.
                self.xray_manager.set_network_down()
                android_vpn.set_state_text("Нет сети — ждём подключения...")
                await self._push_xray_status("network_down", "Нет сети — ждём подключения...")
                return
            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if running:
                logger.info("Сеть пропала — останавливаю Xray")
                await asyncio.to_thread(self.xray_manager.stop)
            self.xray_manager.set_network_down()
            await self._push_xray_status("network_down", "Нет сети — ждём подключения...")
            return

        # UP / INTERFACE_CHANGED — только если probe реально нашёл физическую сеть
        if not state.is_up:
            logger.info("Событие %s без is_up — игнорирую", event.value)
            return

        self._network_ok = True

        if event == NetworkEvent.UP and await self._try_autoconnect():
            # Xray только что стартовал по автоподключению — перезапуск
            # ниже был бы лишним и оборвал бы соединение.
            return

        if not self.config.get("network_auto_reconnect", True):
            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if not running:
                await self._push_xray_status(
                    "stopped",
                    "Сеть восстановлена — нажмите на куб",
                )
            return

        if event == NetworkEvent.INTERFACE_CHANGED:
            if not self.config.get("network_restart_on_iface_change", True):
                return
            logger.info("Сменился физический интерфейс → %r", state.iface)

        if not self._want_xray_running:
            return

        record = self._get_active_record()
        if record is None or record["kind"] != "xray":
            logger.warning("Network up, но нет валидного конфига для перезапуска")
            return

        if is_mobile():
            # На Android перезапускаем только ядро: TUN-интерфейс остаётся
            # живым, поэтому приложения не теряют сеть на время реконнекта.
            try:
                async with self._restart_lock, self._vpn_lock:
                    logger.info("Сеть изменилась — переоткрываю соединение ядра")
                    android_vpn.set_state_text("Переподключение...")
                    await self._push_xray_status("starting", "Переподключение...")
                    await asyncio.to_thread(self.xray_manager.stop)
                    await asyncio.sleep(0.2)
                    await asyncio.to_thread(self.xray_manager.start, record["raw"])
                    android_vpn.set_state_text("")
                    await self._push_xray_status(
                        self.xray_manager.status, self.xray_manager.status_message
                    )
            except Exception as e:
                logger.error("Переподключение ядра упало: %s", e, exc_info=True)
                android_vpn.set_state_text("")
                await self._push_xray_status("error", str(e))
            return

        try:
            async with self._restart_lock:
                logger.info("Сеть восстановлена — перезапускаю Xray")
                await self.xray_manager.restart(record["raw"])
        except Exception as e:
            logger.error("Перезапуск после сети упал: %s", e, exc_info=True)

    # ------------------------------------------------------------------
    # Провайдеры
    # ------------------------------------------------------------------
    def _providers_dir(self) -> Path:
        return app_paths.providers_dir()

    def _list_providers(self) -> list[dict]:
        d = self._providers_dir()
        if not d.exists():
            return []
        out: list[dict] = []
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning("Не удалось прочитать %s: %s", f, e)
                continue
            name = data.get("name") or f.stem
            configs = data.get("configs") or []
            out.append({"name": name, "file": f.name, "count": len(configs)})
        return out

    def _load_provider_configs(self, name: str) -> list[dict]:
        d = self._providers_dir()
        path = d / f"{name}.json"
        if not path.exists():
            logger.warning("Файл провайдера не найден: %s", path)
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error("Не удалось прочитать %s: %s", path, e)
            return []

        records: list[dict] = []
        for i, item in enumerate(data.get("configs") or []):
            kind = item.get("kind", "xray")
            raw = item.get("raw")
            cid = item.get("id") or _config_id(kind, raw)

            meta = dict(item.get("meta") or {})
            if kind == "xray" and isinstance(raw, dict):
                meta = {**self._extract_metadata_from_xray(raw, i), **meta}
            elif kind == "link" and isinstance(raw, str):
                meta = {**self._extract_metadata_from_link(raw, i), **meta}
            meta["index"] = i

            records.append({"id": cid, "kind": kind, "raw": raw, "meta": meta})
        return records

    async def _handle_provider_change(self, name: str | None) -> None:
        if not name:
            return
        providers = await asyncio.to_thread(self._list_providers)
        if not any(p["name"] == name for p in providers):
            logger.warning("Запрошен несуществующий провайдер: %s", name)
            return

        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if running:
            logger.info("Смена провайдера: останавливаю Xray")
            await asyncio.to_thread(self.xray_manager.stop)
            self._want_xray_running = False

        self._ping_generation += 1

        records = await asyncio.to_thread(self._load_provider_configs, name)
        self._loaded_configs = records

        self.config.set("active_provider", name)
        self.config.set("active_config_id", None)
        self.config.save()

        await self._push_state(providers, name, records, -1)
        logger.info("Переключён провайдер: %s (%d конфигов)", name, len(records))

    async def _push_state(
        self,
        providers: list[dict],
        active_provider: str | None,
        records: list[dict],
        selected_index: int,
    ) -> None:
        """Атомарно пушит providers+configs одним вызовом (WebKit надёжнее)."""
        providers_payload = [
            {"name": p["name"], "count": p["count"]} for p in providers
        ]
        configs_payload = []
        for r in records:
            meta = dict(r.get("meta") or {})
            # только плоские поля — без сырого raw
            configs_payload.append({
                "name": meta.get("name") or "Config",
                "protocol": meta.get("protocol"),
                "transport": meta.get("transport"),
                "security": meta.get("security"),
                "insecure": bool(meta.get("insecure")),
                "index": meta.get("index"),
            })

        state = {
            "providers": providers_payload,
            "activeProvider": active_provider,
            "configs": configs_payload,
            "selectedIndex": int(selected_index),
        }
        logger.info(
            "push state: providers=%d active=%r configs=%d selected=%d",
            len(providers_payload), active_provider,
            len(configs_payload), selected_index,
        )
        # Windows WebView2 — прямой evaluate; Linux — через poll-канал
        if sys.platform == "win32":
            payload = json.dumps(state, ensure_ascii=True)
            js = (
                "(function(){try{if(window.applyAppState)window.applyAppState("
                + payload + ");}catch(e){console.error(e);}return true;})()"
            )
            await self._push_js_safe(js)
        else:
            self._queue_js_state("state", state)

    # ------------------------------------------------------------------
    # Bootstrap
    # ------------------------------------------------------------------
    async def _bootstrap(self) -> None:
        await asyncio.sleep(0.05)
        try:
            asyncio.create_task(
                asyncio.to_thread(self.xray_manager.ensure_geofiles)
            )

            # Отложенный выбор версии ядра (заполнил установщик в silent-режиме)
            # разрешаем ДО prune_core_cache, иначе можно снести версию,
            # которую пользователь только что выбрал «оставить».
            pending = self.config.get("xray_version_pending_choice")
            if isinstance(pending, dict) and pending.get("current"):
                await self._push_js_safe(
                    "window.showCoreChoice && window.showCoreChoice("
                    + json.dumps(pending, ensure_ascii=False)
                    + ");"
                )

            asyncio.create_task(
                asyncio.to_thread(self.xray_manager.prune_core_cache)
            )

            providers = await asyncio.to_thread(self._list_providers)
            active = self.config.get("active_provider")
            if not active or not any(p["name"] == active for p in providers):
                active = providers[0]["name"] if providers else None

            records: list[dict] = []
            selected_index = -1

            if active:
                records = await asyncio.to_thread(self._load_provider_configs, active)
                saved_id = self.config.get("active_config_id")
                if saved_id:
                    for i, r in enumerate(records):
                        if r["id"] == saved_id:
                            selected_index = i
                            break

            self.config.set("active_provider", active)
            self.config.set("active_config_id",
                            records[selected_index]["id"] if selected_index >= 0 else None)
            self.config.save()

            self._loaded_configs = records
            await self._push_state(providers, active, records, selected_index)

            # Клиент мог быть выгружен из памяти, а VPN-сервис с ядром —
            # остаться. Подхватываем его, чтобы UI показал реальный статус.
            if is_mobile():
                running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
                if running:
                    self._want_xray_running = True
                    self._start_vpn_notifications()
                    await self._push_xray_status(
                        self.xray_manager.status, self.xray_manager.status_message
                    )
                elif android_vpn.is_established():
                    # TUN есть, а читателя нет: интерфейс «висит» и морозит
                    # все соединения. Снимаем его, сервис оставляем живым.
                    logger.info("TUN без ядра после перезапуска — снимаю интерфейс")
                    android_vpn.release_tun()
                    android_vpn.set_state_text("")

            self.xray_manager.set_loglevel(self.config.get("xray_loglevel", "warning"))
            self.xray_manager.set_log_rotate_minutes(
                int(self.config.get("xray_log_rotate_minutes", 10))
            )

            await self._push_settings()
            await self._push_routing_sets()

            if self.config.get("network_watch_enabled", True):
                self._network_watcher.start(self._handle_network_event)
                logger.info(
                    "NetworkWatcher запущен (interval=%ss)",
                    self._network_watcher.interval,
                )

            # NetworkWatcher не шлёт UP для уже поднятой сети — начальное
            # состояние просто запоминается. Поэтому проверяем сами.
            if self._autoconnect_pending:
                state = await asyncio.to_thread(_probe_network)
                if state.is_up:
                    asyncio.create_task(self._try_autoconnect())

            if self.config.get("ping_on_startup", False) and self._loaded_configs:
                asyncio.create_task(self._handle_ping_all())

            if self.config.get("subscription_auto_update_enabled", True):
                self._start_subscription_auto_update()

            # Галочка автозапуска не должна врать, если задачу убрали извне.
            if supports_autostart():
                import autostart

                self._autostart_actual = await asyncio.to_thread(autostart.is_enabled)
                if self._autostart_actual != bool(
                    self.config.get("autostart_enabled", False)
                ):
                    self.config.set("autostart_enabled", self._autostart_actual)
                    self.config.save()
                    await self._push_settings()

            logger.info(
                "Bootstrap: провайдер=%r, конфигов=%d, выбран=%d, routing=%r",
                active, len(records), selected_index,
                self.config.get("routing_set"),
            )

            # Состояние уже разложено — можно показывать онбординг
            await self._handle_onboarding_ready()
        except Exception as e:
            logger.error("Bootstrap failed: %s", e, exc_info=True)

    # ------------------------------------------------------------------
    # Скачивание
    # ------------------------------------------------------------------
    @staticmethod
    def _looks_like_html(content: bytes) -> bool:
        head = content[:512].lstrip().lower()
        return head.startswith(b"<!doctype") or head.startswith(b"<html")

    @staticmethod
    def _blocking_fetch(url: str) -> tuple[bytes, dict]:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": SUBSCRIPTION_USER_AGENT,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.read(), dict(response.headers)

    async def _fetch_subscription_raw(self, url: str) -> tuple[bytes, dict]:
        content, headers = await asyncio.to_thread(self._blocking_fetch, url)
        logger.info(
            "Ответ сервера: %d байт, Content-Type=%r, HTML=%s",
            len(content), headers.get("Content-Type"),
            self._looks_like_html(content),
        )
        if self._looks_like_html(content):
            raise RuntimeError(
                f"Сервер вернул HTML вместо конфигов. "
                f"Проверьте User-Agent ({SUBSCRIPTION_USER_AGENT!r}) "
                f"или endpoint подписки."
            )
        return content, headers

    # ------------------------------------------------------------------
    # Импорт
    # ------------------------------------------------------------------
    async def _handle_import(self, url: str, name: str) -> None:
        if self._import_lock.locked():
            logger.info("Импорт уже идёт — второй запрос проигнорирован")
            return
        async with self._import_lock:
            await self._import_locked(url, name)

    async def _import_locked(self, url: str, name: str) -> None:
        logger.info("=" * 60)
        logger.info("НАЧАЛО ИМПОРТА ПОДПИСКИ")
        logger.info("URL: %s", url)
        logger.info("Имя от пользователя: %r", name)

        try:
            provider_name, records = await self._import_subscription(url, name)
            providers = await asyncio.to_thread(self._list_providers)
            await self._push_state(providers, provider_name, records, -1)

        except Exception as e:
            logger.error("Ошибка импорта: %s", e, exc_info=True)
            js = (
                "window.showImportError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
            await self._push_js_safe(js)

        logger.info("=" * 60)

    async def _import_subscription(
        self, url: str, name: str | None
    ) -> tuple[str, list[dict]]:
        """Скачивает подписку, сохраняет провайдера и делает его активным.

        Возвращает (имя провайдера, записи конфигов). Бросает исключение,
        если подписку не удалось разобрать — вызывающий сам решает, как
        показать ошибку.
        """
        content, headers = await self._fetch_subscription_raw(url)
        decoded = self._decode_subscription_content(content)
        if decoded is None:
            raise ValueError("Не удалось декодировать тело подписки.")

        logger.info("Первые 300 символов ответа:\n%s",
                    decoded[:300].replace("\n", "\\n"))

        xray_configs = self._parse_xray_configs(decoded)
        share_links: list[str] = []
        if not xray_configs:
            logger.info("Xray-массив не обнаружен, пробую share-ссылки.")
            share_links = self._parse_share_links(decoded)

        if not xray_configs and not share_links:
            raise ValueError(
                "В подписке не найдено ни Xray-конфигов, ни share-ссылок."
            )

        records: list[dict] = []
        if xray_configs:
            for i, cfg in enumerate(xray_configs):
                records.append({
                    "id": _config_id("xray", cfg),
                    "kind": "xray",
                    "raw": cfg,
                    "meta": self._extract_metadata_from_xray(cfg, i),
                })
        else:
            for i, link in enumerate(share_links):
                records.append({
                    "id": _config_id("link", link),
                    "kind": "link",
                    "raw": link,
                    "meta": self._extract_metadata_from_link(link, i),
                })

        logger.info("Распознано конфигов: %d", len(records))

        provider_name = self._resolve_provider_name(name, headers, records)
        provider_name = _sanitize_provider_name(provider_name)
        logger.info("Имя провайдера: %s", provider_name)

        provider_dir = self._providers_dir()
        provider_dir.mkdir(parents=True, exist_ok=True)
        provider_file = provider_dir / f"{provider_name}.json"

        data_to_save = {
            "name": provider_name,
            "url": url,
            "updated_at": time.time(),
            "configs": records,
        }
        provider_file.write_text(
            json.dumps(data_to_save, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Сохранено в %s", provider_file)

        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if running:
            logger.info("Импорт: останавливаю Xray (конфиг сменился)")
            await asyncio.to_thread(self.xray_manager.stop)
            self._want_xray_running = False

        self._ping_generation += 1
        self._loaded_configs = records

        self.config.set("active_provider", provider_name)
        self.config.set("active_config_id", None)
        self.config.save()

        return provider_name, records

    # ------------------------------------------------------------------
    # Онбординг первого запуска
    # ------------------------------------------------------------------
    async def _handle_onboarding_ready(self) -> None:
        """JS готов — решаем, показывать ли онбординг."""
        completed = bool(self.config.get("onboarding_completed", False))
        # Миграция: у существующих пользователей провайдер уже настроен,
        # значит онбординг им не нужен.
        if not completed and self.config.get("active_provider"):
            completed = True
            self.config.set("onboarding_completed", True)
            self.config.save()
            logger.info("Онбординг: провайдер уже настроен — считаем пройденным")

        if completed:
            logger.info("Онбординг: пропущен (уже пройден)")
            return

        logger.info("Онбординг: показываем")
        await self._push_js_safe("window.obStartOnboarding && window.obStartOnboarding();")

    async def _handle_onboarding_import(self, url: str | None) -> None:
        """Импорт подписки прямо из онбординга (без модалки)."""
        url = (url or "").strip()
        if not url:
            await self._push_js_safe(
                "window.obOnboardingImportResult(false, 'Пустая ссылка');"
            )
            return

        if self._import_lock.locked():
            await self._push_js_safe(
                "window.obOnboardingImportResult(false, 'Импорт уже идёт');"
            )
            return

        async with self._import_lock:
            try:
                provider_name, records = await self._import_subscription(url, None)
            except Exception as e:
                logger.error("Онбординг: импорт не удался: %s", e, exc_info=True)
                await self._push_js_safe(
                    "window.obOnboardingImportResult(false, "
                    + json.dumps(str(e), ensure_ascii=False) + ");"
                )
                return

        providers = await asyncio.to_thread(self._list_providers)
        await self._push_state(providers, provider_name, records, -1)
        await self._push_js_safe(
            "window.obOnboardingImportResult(true, "
            + json.dumps(
                f"Провайдер «{provider_name}»: {len(records)} конфигов",
                ensure_ascii=False,
            )
            + ");"
        )

    def _handle_onboarding_finish(self, option: str | None) -> None:
        """Пользователь прошёл онбординг — запоминаем выбор."""
        logger.info("Онбординг завершён: вариант=%r", option)
        self.config.set("onboarding_completed", True)
        self.config.save()

    # ------------------------------------------------------------------
    # Просьба поставить звезду на GitHub
    # ------------------------------------------------------------------
    async def _maybe_show_star_prompt(self) -> None:
        """Показывает просьбу о звезде один раз — при первом подключении."""
        if self.config.get("star_prompt_dismissed", False):
            return
        if not self.config.get("onboarding_completed", False):
            # Во время онбординга не мешаем: покажем при следующем подключении.
            return
        logger.info("Star prompt: показываем")
        await self._push_js_safe("window.obShowStarPrompt && window.obShowStarPrompt();")

    def _handle_star_prompt_dismiss(self) -> None:
        """«Не сейчас» — больше не показываем."""
        logger.info("Star prompt: отклонён пользователем")
        self.config.set("star_prompt_dismissed", True)
        self.config.save()

    # ------------------------------------------------------------------
    # Обновление подписки
    # ------------------------------------------------------------------
    async def _handle_update_subscription(self) -> None:
        if self._import_lock.locked():
            logger.info("Обновление/импорт уже идёт — запрос проигнорирован")
            return
        async with self._import_lock:
            await self._update_subscription_locked()

    async def _refresh_provider(self, provider_name: str) -> list[dict]:
        """Скачивает и перезаписывает файл провайдера. Возвращает records."""
        provider_file = self._providers_dir() / f"{provider_name}.json"
        if not provider_file.exists():
            raise ValueError("Файл провайдера не найден")

        try:
            data = json.loads(provider_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error("Не читается %s: %s", provider_file, e)
            raise ValueError(str(e)) from e

        url = data.get("url")
        if not url:
            raise ValueError("Для этого провайдера не сохранён URL подписки")

        content, _headers = await self._fetch_subscription_raw(url)
        decoded = self._decode_subscription_content(content)
        if decoded is None:
            raise ValueError("Не удалось декодировать тело подписки.")

        xray_configs = self._parse_xray_configs(decoded)
        share_links: list[str] = []
        if not xray_configs:
            share_links = self._parse_share_links(decoded)
        if not xray_configs and not share_links:
            raise ValueError("В подписке не найдено конфигов.")

        records: list[dict] = []
        if xray_configs:
            for i, cfg in enumerate(xray_configs):
                records.append({
                    "id": _config_id("xray", cfg),
                    "kind": "xray",
                    "raw": cfg,
                    "meta": self._extract_metadata_from_xray(cfg, i),
                })
        else:
            for i, link in enumerate(share_links):
                records.append({
                    "id": _config_id("link", link),
                    "kind": "link",
                    "raw": link,
                    "meta": self._extract_metadata_from_link(link, i),
                })

        data_to_save = {
            "name": provider_name,
            "url": url,
            "updated_at": time.time(),
            "configs": records,
        }
        provider_file.write_text(
            json.dumps(data_to_save, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Провайдер %r обновлён: %d конфигов", provider_name, len(records))
        return records

    async def _apply_refreshed_provider(
        self, provider_name: str, records: list[dict]
    ) -> None:
        """Применяет обновлённые records активного провайдера (5.2)."""
        prev_id = self.config.get("active_config_id")
        from runtime_utils import select_active_index

        selected = select_active_index(records, prev_id)

        new_id = records[selected]["id"] if selected >= 0 else None
        self.config.set("active_config_id", new_id)
        self.config.save()

        self._loaded_configs = records
        self._ping_generation += 1

        providers = await asyncio.to_thread(self._list_providers)
        await self._push_state(providers, provider_name, records, selected)

        running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
        if running and selected >= 0 and new_id != prev_id:
            record = records[selected]
            if record["kind"] == "xray":
                try:
                    async with self._restart_lock:
                        logger.info("Перезапуск Xray после обновления подписки")
                        await self.xray_manager.restart(record["raw"])
                except Exception as e:
                    logger.error(
                        "Перезапуск после обновления подписки упал: %s",
                        e, exc_info=True,
                    )
            else:
                logger.info("Обновление подписки: выбран link-конфиг, Xray не трогаю")

        if self.config.get("ping_after_subscription_update", False) and records:
            asyncio.create_task(self._handle_ping_all())

    async def _update_subscription_locked(self) -> None:
        provider_name = self.config.get("active_provider")
        if not provider_name:
            await self._push_js_safe(
                "window.showImportError('Нет активного провайдера');"
            )
            return

        await self._push_js_safe("window.setRefreshBusy(true);")
        try:
            records = await self._refresh_provider(provider_name)
            await self._apply_refreshed_provider(provider_name, records)
        except Exception as e:
            logger.error("Ошибка обновления подписки: %s", e, exc_info=True)
            await self._push_js_safe(
                "window.showImportError("
                + json.dumps(str(e), ensure_ascii=False)
                + ");"
            )
        finally:
            await self._push_js_safe("window.setRefreshBusy(false);")

    # ------------------------------------------------------------------
    # Автообновление подписок
    # ------------------------------------------------------------------
    SUBSCRIPTION_UPDATE_INTERVAL = 3600.0
    SUBSCRIPTION_UPDATE_FIRST_DELAY = 60.0

    def _start_subscription_auto_update(self) -> None:
        if self._subscription_task is not None and not self._subscription_task.done():
            return
        try:
            self._subscription_task = asyncio.create_task(
                self._subscription_auto_update_loop()
            )
            logger.info("Автообновление подписок запущено")
        except RuntimeError:
            self._subscription_task = None

    async def _stop_subscription_auto_update(self) -> None:
        task = self._subscription_task
        self._subscription_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.info("Автообновление подписок остановлено")

    async def _subscription_auto_update_loop(self) -> None:
        try:
            await asyncio.sleep(self.SUBSCRIPTION_UPDATE_FIRST_DELAY)
            while True:
                await self._subscription_auto_update_once()
                await asyncio.sleep(self.SUBSCRIPTION_UPDATE_INTERVAL)
        except asyncio.CancelledError:
            return

    async def _subscription_auto_update_once(self) -> None:
        if self._import_lock.locked():
            logger.info("Автообновление подписок: импорт уже идёт — пропуск")
            return
        async with self._import_lock:
            providers = await asyncio.to_thread(self._list_providers)
            active = self.config.get("active_provider")
            for provider in providers:
                name = provider["name"]
                try:
                    records = await self._refresh_provider(name)
                except Exception as e:
                    logger.warning(
                        "Автообновление подписки %r не удалось: %s", name, e
                    )
                    continue
                if name == active:
                    try:
                        await self._apply_refreshed_provider(name, records)
                    except Exception as e:
                        logger.error(
                            "Применение обновлённой подписки %r упало: %s",
                            name, e, exc_info=True,
                        )

    # ------------------------------------------------------------------
    # Парсинг
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_xray_configs(decoded: str) -> list[dict]:
        try:
            obj = json.loads(decoded)
        except json.JSONDecodeError:
            return []
        items = obj if isinstance(obj, list) else [obj]
        configs = []
        for item in items:
            if isinstance(item, dict) and "outbounds" in item:
                configs.append(item)
        return configs

    @staticmethod
    def _extract_metadata_from_xray(cfg: dict, index: int) -> dict:
        from net_utils import xdrive_encryption_missing

        meta = {
            "index": index,
            "name": cfg.get("remarks") or cfg.get("name") or f"Config #{index}",
            "protocol": "?",
            "transport": "tcp",
            "security": "none",
            "type": "json",
        }
        try:
            outbounds = cfg.get("outbounds") or []
            target = None
            for ob in outbounds:
                proto = ob.get("protocol")
                if proto and proto not in ("freedom", "blackhole", "dns"):
                    target = ob
                    break
            if target:
                meta["protocol"] = (target.get("protocol") or "?").lower()
                stream = target.get("streamSettings") or {}
                net = (stream.get("network") or stream.get("method") or "tcp").lower()
                meta["transport"] = net
                sec = (stream.get("security") or "none").lower()
                # XDRIVE: TLS внутри бакета не применяется и в настройках
                # транспорта не описывается — тег security не показываем.
                meta["security"] = "" if net == "xdrive" else (sec or "none")
                if net == "xdrive":
                    meta["insecure"] = xdrive_encryption_missing(cfg)
        except Exception as exc:
            logger.debug("_extract_metadata_from_xray: %s", exc)
        return meta

    @staticmethod
    def _extract_metadata_from_link(link: str, index: int) -> dict:
        meta = {
            "index": index,
            "name": f"Config #{index}",
            "protocol": "?",
            "transport": "tcp",
            "security": "none",
            "type": "link",
        }
        try:
            if link.lower().startswith("vmess://"):
                b64 = link[len("vmess://"):]
                padding = 4 - (len(b64) % 4)
                if padding != 4:
                    b64 += "=" * padding
                obj = json.loads(base64.b64decode(b64).decode("utf-8"))
                meta["protocol"] = "vmess"
                if obj.get("ps"):
                    meta["name"] = obj["ps"]
                net = (obj.get("net") or "tcp").lower()
                meta["transport"] = net
                sec = (obj.get("tls") or "").lower()
                # XDRIVE: TLS внутри бакета не применяется — не показываем.
                meta["security"] = "" if net == "xdrive" else (sec if sec else "none")
                if net == "xdrive":
                    meta["insecure"] = str(obj.get("encryption") or "").lower() in (
                        "", "none"
                    )
                return meta

            parsed = urlparse(link)
            meta["protocol"] = (parsed.scheme or "?").lower()
            if parsed.fragment:
                meta["name"] = unquote(parsed.fragment)
            qs = parse_qs(parsed.query)
            net = (qs.get("type", ["tcp"])[0] or "tcp").lower()
            meta["transport"] = net
            sec = (qs.get("security", ["none"])[0] or "none").lower()
            # XDRIVE: TLS внутри бакета не применяется — не показываем.
            meta["security"] = "" if net == "xdrive" else sec
            if net == "xdrive":
                meta["insecure"] = (
                    str(qs.get("encryption", ["none"])[0] or "none").lower()
                    in ("", "none")
                )
        except Exception as exc:
            logger.debug("_extract_metadata_from_link: %s", exc)
        return meta

    @staticmethod
    def _parse_share_links(decoded: str) -> list[str]:
        proto_re = re.compile(
            r"^(vless|vmess|trojan|ss|ssr|hysteria|hysteria2|hy2|tuic)://",
            re.IGNORECASE,
        )
        links = []
        for line in decoded.splitlines():
            line = line.strip()
            if line and proto_re.match(line):
                links.append(line)
        return links

    @staticmethod
    def _decode_subscription_content(content: bytes) -> str | None:
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            logger.info("UTF-8 не подошёл, пробую Base64...")

        try:
            b64_str = content.decode("ascii", errors="ignore").strip()
            b64_str = re.sub(r"\s+", "", b64_str)
            padding = 4 - (len(b64_str) % 4)
            if padding != 4:
                b64_str += "=" * padding
            return base64.b64decode(b64_str, validate=True).decode("utf-8")
        except Exception as e:
            logger.info("Base64 не подошёл: %s", e)

        try:
            return base64.urlsafe_b64decode(content).decode("utf-8")
        except Exception as e:
            logger.info("URL-safe Base64 не подошёл: %s", e)

        try:
            return content.decode("utf-8", errors="ignore")
        except Exception:
            return None

    @staticmethod
    def _resolve_provider_name(
        user_name: str, headers: dict, records: list[dict]
    ) -> str:
        for r in records:
            if r["kind"] == "link" and isinstance(r["raw"], str):
                link = r["raw"]
                if "#" in link:
                    frag = link.split("#", 1)[1].strip()
                    if frag:
                        return unquote(frag)

        cd = headers.get("Content-Disposition", "")
        m = re.search(r'filename="?([^";]+)"?', cd)
        if m:
            return m.group(1).replace(".json", "").strip()

        if user_name and user_name.strip():
            return user_name.strip()

        return f"provider_{int(time.time())}"

    # ------------------------------------------------------------------
    # Выбор конфига
    # ------------------------------------------------------------------
    async def _handle_config_selection(self, index) -> None:
        try:
            # JSON/JS bridge может отдать int, float или str
            try:
                index = int(index)
            except (TypeError, ValueError):
                logger.warning("select_config: плохой index=%r", index)
                return
            if not (0 <= index < len(self._loaded_configs)):
                logger.warning(
                    "Недопустимый индекс конфига: %r (всего %d)",
                    index, len(self._loaded_configs),
                )
                return

            record = self._loaded_configs[index]
            name = record["meta"].get("name") or f"Config #{index}"
            old_id = self.config.get("active_config_id")

            self.config.set("active_config_id", record["id"])
            self.config.save()
            logger.info("Выбран конфиг [%d] id=%s: %s (kind=%s)",
                        index, record["id"], name, record["kind"])

            # Подтверждаем выбор в UI (на случай рассинхрона)
            await self._push_state(
                await asyncio.to_thread(self._list_providers),
                self.config.get("active_provider"),
                self._loaded_configs,
                index,
            )

            if old_id == record["id"]:
                logger.info("Активный конфиг не изменился — перезапуск не нужен")
                return

            running = await asyncio.to_thread(lambda: self.xray_manager.is_running)
            if not running:
                return

            if record["kind"] != "xray":
                logger.info("Смена конфига: link-конфиг, останавливаю Xray")
                await asyncio.to_thread(self.xray_manager.stop)
                self._want_xray_running = False
                await self._push_xray_status(
                    "error", "Link-конфиг ещё не поддерживается"
                )
                return

            self._want_xray_running = True
            try:
                async with self._restart_lock:
                    logger.info("Перезапуск Xray после смены активного конфига")
                    await self.xray_manager.restart(record["raw"])
            except Exception as e:
                logger.error(
                    "Перезапуск после смены конфига упал: %s", e, exc_info=True
                )
                await self._push_xray_status(
                    "error", f"Не удалось перезапустить Xray: {e}"
                )
        finally:
            # Кнопки заблокированы с момента клика, пока ядро не ответит.
            await self._release_ui_busy()

    # ------------------------------------------------------------------
    # Windows-специфичное
    # ------------------------------------------------------------------
    def _apply_dark_titlebar(self):
        if sys.platform != "win32":
            return
        try:
            native = self.window._impl.native
            if native is None:
                return
            try:
                hwnd = int(native.Handle.ToInt64())
            except Exception:
                hwnd = int(native.Handle.ToInt32())
            if not hwnd:
                return

            dwm = ctypes.windll.dwmapi
            value = ctypes.c_int(1)

            for attr in (20, 19):
                res = dwm.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
                )
                if res == 0:
                    break
        except Exception as exc:
            logger.warning("Не удалось применить тёмный заголовок: %s", exc)

    @staticmethod
    def _apply_native_backcolor(native):
        if sys.platform != "win32" or native is None or _Color is None:
            return
        try:
            native.BackColor = _Color.FromArgb(*BG_COLOR)
        except Exception as exc:
            logger.debug("BackColor не применился: %s", exc)
