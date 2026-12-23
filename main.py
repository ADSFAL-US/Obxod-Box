import asyncio
import atexit
import faulthandler
import logging
import os
import sys
import threading
import time
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

# Файловый лог и faulthandler добавляются в App.startup: на Android каталог
# логов доступен только после создания toga.App (app.paths).
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# Контекст запуска: при elevation профиль пользователя может отличаться
# (UAC с паролем другого админа), и тогда LOCALAPPDATA/TEMP/DOTNET_ROOT
# указывают не туда. Без этой строки такие падения неотличимы от обычных.
logger.info(
    "Запуск: exe=%s cwd=%s USERPROFILE=%s LOCALAPPDATA=%s TEMP=%s "
    "DOTNET_ROOT=%s argv=%s",
    sys.executable,
    os.getcwd(),
    os.environ.get("USERPROFILE"),
    os.environ.get("LOCALAPPDATA"),
    os.environ.get("TEMP"),
    os.environ.get("DOTNET_ROOT"),
    sys.argv[1:],
)

# ВАЖНО: до импорта toga. Toga загружает CLR при импорте и запоминает
# выбранный рантайм; чужой DOTNET_ROOT уводит hostfxr на старую установку
# без нужной версии, и Toga молча откатывается на .NET Framework.
import dotnet_runtime  # noqa: E402

dotnet_runtime.prepare_env()

# CLR нужно выбрать до импорта наших модулей: они делают `import clr`
# на уровне модуля, а pythonnet фиксирует рантайм при первой загрузке.
dotnet_runtime.select_runtime()

import toga  # noqa: E402

import app_paths  # noqa: E402
import single_instance  # noqa: E402
from config import Config  # noqa: E402
from loading_window import LoadingWindow  # noqa: E402
from main_window import MainWindow  # noqa: E402
from net_utils import (  # noqa: E402
    RECOMMENDED_XRAY_VERSION,
    SUPPORTED_XRAY_VERSIONS,
    XRAY_RELEASES,
    elevation_diagnostics,
    is_admin,
    relaunch_as_admin,
    was_elevated_attempt,
)
from platform_info import (  # noqa: E402
    Platform,
    get_platform,
    is_mobile,
    supports_system_tray,
)
from ui_watchdog import UIWatchdog  # noqa: E402

# Сколько ждём проверку обновления при фоновом старте: при офлайне иконка
# в трее не должна задерживаться.
BACKGROUND_UPDATE_TIMEOUT = 5.0


class App(toga.App):
    def __init__(self, *args, start_in_tray: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_in_tray = start_in_tray

    def startup(self):
        app_paths.bind(self)
        self._setup_file_logging()
        self._main_window_ready = False
        self._finish_task = None
        self._startup_stages_task = None
        self._main_window_wrapper = None
        # На Android присваивание None в main_window бросает ValueError
        # («Apps without main windows are not supported»), поэтому только
        # на десктопе сбрасываем явно.
        if not is_mobile():
            self.main_window = None
        self._watchdog = None
        self._heartbeat_task = None
        self._instance_server = None
        self.loading_window = None

        # Конфиг создаётся здесь, а не в LoadingWindow: при фоновом старте
        # загрузочного окна нет, а конфиг нужен всем.
        self.config = Config()
        self._write_xray_snapshot()

        # Крестик на main_window в Toga = запрос выхода из app.
        # Без on_exit приложение либо гасится, либо окно ломается.
        self.on_exit = self._on_app_exit

        self._start_instance_server()
        self._start_watchdog()

        if is_mobile():
            # На Android второе окно невозможно: единственное окно само
            # сменит загрузочный экран на основной UI. Toga требует, чтобы
            # main_window был выставлен до конца startup().
            self._start_main_window(show_loading=True)
            if self._main_window_wrapper is not None:
                self.main_window = self._main_window_wrapper.window
            return

        if self.start_in_tray and self._can_start_in_tray():
            logger.info("Фоновый старт: загрузочное окно не нужно")
            self._start_main_window(start_hidden=True)
        else:
            self.loading_window = LoadingWindow(self, self.on_loading_complete)

    def _setup_file_logging(self) -> None:
        """Файловый лог и faulthandler — после app_paths.bind()."""
        try:
            log_dir = app_paths.logs_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(log_dir / "app.log", encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            logging.getLogger().addHandler(handler)
        except Exception as e:  # pragma: no cover
            logger.warning("Файловый лог не включён: %s", e)
        # В silent-режиме (pythonw) stderr нет — падение нативного кода иначе не увидеть.
        try:
            fault_file = (app_paths.logs_dir() / "fault.log").open("a", encoding="utf-8")
            faulthandler.enable(file=fault_file, all_threads=True)
        except Exception as e:  # pragma: no cover
            logger.warning("faulthandler не включён: %s", e)

    def _write_xray_snapshot(self) -> None:
        """Снимок версий ядра, которым собран этот клиент.

        Единственный источник, по которому установщик узнаёт диапазон
        обновляемой версии клиента.
        """
        try:
            self.config.set("xray_snapshot", {
                "recommended": RECOMMENDED_XRAY_VERSION,
                "supported": list(SUPPORTED_XRAY_VERSIONS),
                "releases": [list(r) for r in XRAY_RELEASES],
            })
            self.config.save()
        except Exception as e:
            logger.warning("Не удалось записать xray_snapshot: %s", e)

    def _can_start_in_tray(self) -> bool:
        """Быстрые проверки: можно ли стартовать без загрузочного окна."""
        try:
            if not dotnet_runtime.is_installed():
                logger.info("Фоновый старт: .NET рантайм не установлен")
                return False
        except Exception as e:
            logger.info("Фоновый старт: проверка .NET не удалась: %s", e)
            return False

        from net_utils import xray_binary_name

        xray_exe = app_paths.bin_dir() / xray_binary_name()
        geo_dir = app_paths.geo_dir()
        if not xray_exe.exists():
            logger.info("Фоновый старт: %s отсутствует", xray_exe)
            return False
        for name in ("geoip.dat", "geosite.dat"):
            if not (geo_dir / name).exists():
                logger.info("Фоновый старт: %s отсутствует", geo_dir / name)
                return False

        try:
            from xray_manager import probe_core_version

            installed = probe_core_version(xray_exe)
            selected = self.config.get("xray_version")
            if not installed:
                # Бинарь не отвечает — без загрузочного окна не разберёмся.
                logger.info("Фоновый старт: версия ядра не определена")
                return False
            if selected and installed != selected:
                logger.info(
                    "Фоновый старт: версия ядра %s != выбранной %s",
                    installed, selected,
                )
                return False
        except Exception as e:
            logger.info("Фоновый старт: версия ядра не определена: %s", e)
            return False

        if not self.config.get("auto_update_enabled", True):
            return True

        try:
            import auto_update
            from version import __version__ as app_version

            result: dict = {}

            def _check() -> None:
                try:
                    result["update"] = auto_update.check_for_update(app_version)
                except Exception as exc:
                    logger.debug("Фоновый старт: проверка обновления: %s", exc)

            t = threading.Thread(target=_check, name="bg-update-check", daemon=True)
            t.start()
            t.join(timeout=BACKGROUND_UPDATE_TIMEOUT)
            if t.is_alive():
                logger.info("Фоновый старт: проверка обновления не уложилась в таймаут")
                return True
            if result.get("update"):
                logger.info("Фоновый старт: есть обновление клиента")
                return False
        except Exception as e:
            logger.info("Фоновый старт: проверка обновления не удалась: %s", e)
        return True

    def _start_main_window(self, start_hidden: bool = False,
                           show_loading: bool = False) -> None:
        try:
            self._main_window_wrapper = MainWindow(
                self, self.on_main_window_ready, start_hidden=start_hidden,
                show_loading=show_loading,
            )
            self.main_window = self._main_window_wrapper.window
            if start_hidden:
                # Скрытое окно может не загрузить WebView2, а иконка в трее
                # нужна сразу — ставим её, не дожидаясь on_webview_load.
                self._main_window_wrapper._schedule_install_tray()
        except Exception as e:
            logger.error("Не удалось создать главное окно: %s", e, exc_info=True)
            if self.loading_window is not None:
                try:
                    self.loading_window.set_status(f"Ошибка запуска: {e}")
                except Exception as exc:
                    logger.debug("_start_main_window: %s", exc)
            elif start_hidden:
                # Фоновый старт без загрузочного окна: иначе пользователь
                # останется без единого окна и без иконки в трее.
                logger.warning("Фоновый старт не удался — показываю загрузочное окно")
                self.loading_window = LoadingWindow(self, self.on_loading_complete)

    # ------------------------------------------------------------------
    # Единственный экземпляр
    # ------------------------------------------------------------------
    def _start_instance_server(self) -> None:
        """Слушает запросы второго запуска: «разверни окно»."""
        if is_mobile():
            return
        try:
            self._instance_server = single_instance.InstanceServer(
                self._restore_from_second_instance
            )
            self._instance_server.start()
        except Exception as e:
            logger.warning("instance server не запущен: %s", e)

    def _restore_from_second_instance(self) -> bool:
        """Вызывается из потока сервера. True — UI реально развернул окно."""
        wrapper = getattr(self, "_main_window_wrapper", None)
        if wrapper is None:
            # Приложение ещё стартует — окно появится само
            logger.info("Второй экземпляр: главное окно ещё не создано")
            return True

        done = threading.Event()
        result = {"ok": False}

        def _do() -> None:
            try:
                wrapper._restore_from_tray()
                result["ok"] = True
            except Exception as e:
                logger.warning("restore from second instance failed: %s", e)
            finally:
                done.set()

        wrapper._ui_deferred(_do)
        # UI-поток завис — BeginInvoke не выполнится, и мы это увидим
        if not done.wait(timeout=3.0):
            logger.warning("UI не ответил на запрос разворачивания за 3 c")
            return False
        return result["ok"]

    # ------------------------------------------------------------------
    # Сторож UI-потока
    # ------------------------------------------------------------------
    def _start_watchdog(self) -> None:
        if is_mobile():
            # На Android os._exit(0) убивает процесс без onDestroy.
            return
        try:
            self._watchdog = UIWatchdog(
                _APP_DIR, logs_dir=app_paths.logs_dir(),
                on_restart=self._watchdog_restart,
            )
            self._watchdog.start()
            self._heartbeat_task = asyncio.create_task(self._heartbeat())
        except Exception as e:
            logger.warning("UI watchdog не запущен: %s", e)

    async def _heartbeat(self) -> None:
        """Тикает только пока event loop (он же UI-поток) жив."""
        while True:
            watchdog = self._watchdog
            if watchdog is not None:
                watchdog.beat()
            await asyncio.sleep(0.5)

    def _watchdog_restart(self) -> None:
        """Вызывается из потока сторожа, когда UI уже мёртв."""
        wrapper = getattr(self, "_main_window_wrapper", None)
        manager = getattr(wrapper, "xray_manager", None)
        if manager is None:
            return
        try:
            t = threading.Thread(target=manager.stop, name="xray-stop-restart", daemon=True)
            t.start()
            t.join(timeout=3.0)
        except Exception as e:
            logger.warning("watchdog: остановка Xray не удалась: %s", e)

    def _on_app_exit(self, app, **kwargs):
        """True — выйти; False — остаться в трее."""
        wrapper = getattr(self, "_main_window_wrapper", None)
        if wrapper is not None and not getattr(wrapper, "_user_requested_exit", False):
            logger.info("on_exit: сворачиваем в трей, app не завершаем")
            try:
                wrapper.request_hide_to_tray()
            except Exception as e:
                logger.warning("hide on exit failed: %s", e)
            return False
        logger.info("on_exit: пользователь запросил выход")
        if wrapper is not None:
            try:
                wrapper.prepare_for_exit()
            except Exception as e:
                logger.debug("prepare_for_exit: %s", e)
        return True

    def on_loading_complete(self):
        """DOM загрузочного окна готов — запускаем этапы скачивания."""
        if self.loading_window is None:
            return
        if self._startup_stages_task is None:
            self._startup_stages_task = asyncio.create_task(
                self._run_startup_stages()
            )

    async def _run_startup_stages(self):
        loading_window = self.loading_window
        if loading_window is None:
            return

        try:
            await loading_window.run_download_stages()
        except Exception as e:
            logger.error("Этапы загрузки упали: %s", e, exc_info=True)

        # На случай, если за время скачивания окно уже закрыли
        if self.loading_window is None:
            return

        # Теперь создаём главное окно
        self._start_main_window()

    def on_main_window_ready(self):
        if not self._main_window_ready:
            self._main_window_ready = True
            logger.info("WebView главного окна загружен. Открываем приложение...")
            wrapper = self._main_window_wrapper
            if wrapper is not None:
                if self.start_in_tray and supports_system_tray():
                    # Окно уже скрыто в __init__; _hide_to_tray выставит флаги,
                    # чтобы JS-мост не дёргал WebView2 у невидимого окна.
                    wrapper._ui_deferred(wrapper._hide_to_tray)
                else:
                    if self.start_in_tray:
                        logger.warning(
                            "Фоновый старт: трей не поддерживается — показываю окно"
                        )
                    wrapper.window.show()
        if self._finish_task is None:
            self._finish_task = asyncio.create_task(self._finish_loading())

    async def _finish_loading(self):
        loading_window = self.loading_window
        if loading_window is None:
            return
        loading_window.set_progress(100)
        loading_window.set_status("Готово")
        await loading_window._apply_progress()
        await loading_window._apply_status()
        # маленькая пауза, чтобы пользователь увидел 100%
        await asyncio.sleep(0.25)
        try:
            loading_window.window.close()
        except Exception as e:
            logger.debug("loading window close failed: %s", e)
        self.loading_window = None


def _ensure_admin() -> None:
    """Windows — UAC, Linux — pkexec. Android — ничего."""
    if is_mobile():
        return
    if get_platform() == Platform.LINUX:
        _ensure_admin_linux()
        return
    if sys.platform != "win32":
        return
    if is_admin():
        logger.info("Запуск с правами администратора")
        return

    if was_elevated_attempt():
        logger.warning(
            "Повышение прав уже запрашивалось. "
            "TUN-режим будет недоступен, PROXY будет работать."
        )
        return

    logger.info(
        "Нет прав администратора — запрашиваю UAC... (%s)",
        elevation_diagnostics(),
    )
    if relaunch_as_admin():
        sys.exit(0)

    logger.warning(
        "UAC отклонён или не удался. "
        "TUN-режим будет недоступен, PROXY будет работать."
    )


def _ensure_admin_linux() -> None:
    """Linux: повышение прав через pkexec (перезапуск процесса)."""
    if is_admin():
        logger.info("Запуск с правами root")
        return
    if was_elevated_attempt():
        logger.warning(
            "Повышение прав уже запрашивалось. "
            "TUN-режим будет недоступен, PROXY будет работать."
        )
        return
    logger.info("Нет прав root — запрашиваю pkexec...")
    if relaunch_as_admin():
        sys.exit(0)
    logger.warning(
        "pkexec отклонён или недоступен. "
        "TUN-режим будет недоступен, PROXY будет работать."
    )


def _wait_for_previous_instance() -> None:
    """Ждём выхода старого процесса после аварийного перезапуска.

    WebView2 не поддерживает два процесса на одной user data folder, поэтому
    новая копия не должна стартовать раньше, чем умрёт старая.
    """
    pid = None
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--wait-pid" and i + 1 < len(argv):
            try:
                pid = int(argv[i + 1])
            except ValueError:
                pid = None
            break
        if arg.startswith("--wait-pid="):
            try:
                pid = int(arg.split("=", 1)[1])
            except ValueError:
                pid = None
            break

    if not pid or pid == os.getpid():
        return

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if not single_instance.pid_alive(pid):
            logger.info("Предыдущий экземпляр (pid=%d) завершился", pid)
            return
        time.sleep(0.2)
    logger.warning("Предыдущий экземпляр (pid=%d) не завершился за 15 c", pid)


def _handle_second_instance(start_in_tray: bool = False) -> bool:
    """Второй запуск: развернуть уже работающее окно.

    True — можно продолжать запуск (мы стали единственным экземпляром,
    например после перезапуска зависшего).
    """
    if single_instance.request_restore():
        if start_in_tray:
            logger.info("Приложение уже запущено — фоновый запуск, окно не разворачиваю")
        else:
            logger.info("Приложение уже запущено — разворачиваю существующее окно")
        return False

    pid = single_instance.stale_pid()
    if pid is None:
        logger.warning(
            "Экземпляр уже запущен, но не отвечает и его pid неизвестен "
            "(возможно, запущена старая версия)"
        )
        single_instance.show_already_running()
        return False

    logger.warning("Экземпляр (pid=%d) не отвечает", pid)
    if not single_instance.ask_restart_stale():
        logger.info("Пользователь отказался перезапускать зависший экземпляр")
        return False

    if not single_instance.terminate_pid(pid):
        logger.error("Не удалось завершить зависший экземпляр (pid=%d)", pid)
        return False

    logger.info("Зависший экземпляр (pid=%d) завершён", pid)
    time.sleep(0.3)
    if not single_instance.acquire(retries=15, delay=0.2):
        logger.error("Не удалось стать единственным экземпляром после перезапуска")
        return False
    return True


def main():
    _wait_for_previous_instance()

    start_in_tray = "--tray" in sys.argv[1:]

    linux = get_platform() == Platform.LINUX
    if linux:
        # Повышение прав перезапускает процесс — до захвата блокировки,
        # иначе старый и новый процессы подерутся за неё.
        _ensure_admin()

    if not single_instance.acquire(retries=20 if linux else 0):
        if not _handle_second_instance(start_in_tray):
            return None
    atexit.register(single_instance.release)

    if not linux:
        _ensure_admin()
    return App(
        "Obxod-BOX",
        "org.obxod.box",
        icon=_app_icon(),
        start_in_tray=start_in_tray,
    )


def _app_icon():
    """Иконка приложения: .ico на Windows, .png на остальных платформах."""
    assets = _APP_DIR / "assets"
    candidates = ("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png", "icon.ico")
    for name in candidates:
        path = assets / name
        if path.exists():
            return path
    return None


if __name__ == "__main__":
    app = main()
    if app is None:
        sys.exit(0)
    app.main_loop()
    print("приложение завершило работу")
