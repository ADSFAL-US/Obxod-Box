"""Android VpnService: TUN-интерфейс для ядра Xray.

Сервис `ObxodVpnService` создаёт VPN-интерфейс и держит его fd. Ядро
получает этот fd через переменную окружения `XRAY_TUN_FD` и читает/пишет
пакеты само (tun-инбаунд), поэтому tun2socks не нужен.

Модуль ничего не делает на десктопе: все функции возвращают «недоступно».
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

logger = logging.getLogger(__name__)

SERVICE_CLASS = "org.obxod.obxod_box.ObxodVpnService"
ACTION_START = "org.obxod.obxod_box.vpn.START"
ACTION_STOP = "org.obxod.obxod_box.vpn.STOP"
ACTION_RELEASE_TUN = "org.obxod.obxod_box.vpn.RELEASE_TUN"
ACTION_STATE = "org.obxod.obxod_box.vpn.STATE"
ACTION_UPDATE = "org.obxod.obxod_box.vpn.UPDATE"


def _available() -> bool:
    try:
        from platform_info import get_platform, Platform

        return get_platform() == Platform.ANDROID
    except Exception:
        return False


def _activity():
    from java import jclass  # type: ignore

    return jclass("org.beeware.android.MainActivity").singletonThis


def _context():
    activity = _activity()
    return activity.getApplicationContext()


def is_established() -> bool:
    """True, если VPN-интерфейс уже создан и fd доступен."""
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        return bool(jclass(SERVICE_CLASS).isEstablished())
    except Exception as e:
        logger.debug("is_established: %s", e)
        return False


def is_alive() -> bool:
    """True, если сервис запущен (TUN при этом может быть уже снят)."""
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        return bool(jclass(SERVICE_CLASS).isAlive())
    except Exception as e:
        logger.debug("is_alive: %s", e)
        return False


def tun_fd() -> int:
    """fd TUN-интерфейса или -1."""
    if not _available():
        return -1
    try:
        from java import jclass  # type: ignore

        return int(jclass(SERVICE_CLASS).getTunFd())
    except Exception as e:
        logger.debug("tun_fd: %s", e)
        return -1


async def ensure_prepared(app, timeout: float = 60.0) -> bool:
    """Спрашивает у системы разрешение на VPN (диалог), если нужно.

    Возвращает True, если приложение вправе создавать VPN-интерфейс.
    """
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        vpn_service = jclass("android.net.VpnService")
        intent = vpn_service.prepare(_context())
        if intent is None:
            return True

        done = asyncio.get_running_loop().create_future()

        def on_result(result_code, data):
            # RESULT_OK == -1
            if not done.done():
                done.set_result(result_code == -1)

        # start_activity живёт в нативной реализации (toga_android), не в App.
        impl = getattr(app, "_impl", app)
        impl.start_activity(intent, on_complete=on_result)
        try:
            return await asyncio.wait_for(done, timeout)
        except asyncio.TimeoutError:
            logger.warning("Пользователь не ответил на запрос VPN")
            return False
    except Exception as e:
        logger.warning("ensure_prepared: %s", e)
        return False


def start_service() -> bool:
    """Запускает VpnService (создаёт TUN)."""
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        context = _context()
        intent = jclass("android.content.Intent")(context, jclass(SERVICE_CLASS))
        intent.setAction(ACTION_START)
        context.startService(intent)
        return True
    except Exception as e:
        logger.warning("start_service: %s", e)
        return False


def stop_service() -> None:
    if not _available():
        return
    try:
        from java import jclass  # type: ignore

        # Сервис держит система как VpnService, поэтому stopService() его не
        # уничтожает. Закрываем TUN и зовём stopSelf() напрямую в том же
        # процессе — это гарантированно снимает интерфейс.
        jclass(SERVICE_CLASS).shutdown()
    except Exception as e:
        logger.debug("stop_service: %s", e)
        try:
            from java import jclass  # type: ignore

            context = _context()
            intent = jclass("android.content.Intent")(context, jclass(SERVICE_CLASS))
            context.stopService(intent)
        except Exception as e2:
            logger.debug("stop_service fallback: %s", e2)


async def is_paused() -> bool:
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        return bool(jclass(SERVICE_CLASS).isPaused())
    except Exception as e:
        logger.debug("is_paused: %s", e)
        return False


async def ensure_notifications(app, timeout: float = 30.0) -> bool:
    """Просит разрешение на уведомления (Android 13+)."""
    if not _available():
        return False
    try:
        context = _context()
        pm = context.getPackageManager()
        name = "android.permission.POST_NOTIFICATIONS"
        if pm.checkPermission(name, context.getPackageName()) == 0:
            return True

        done = asyncio.get_running_loop().create_future()

        def on_result(permissions, grant_results):
            if not done.done():
                done.set_result(bool(grant_results) and grant_results[0] == 0)

        impl = getattr(app, "_impl", app)
        impl.request_permissions([name], on_complete=on_result)
        try:
            return await asyncio.wait_for(done, timeout)
        except asyncio.TimeoutError:
            logger.warning("Пользователь не ответил на запрос уведомлений")
            return False
    except Exception as e:
        logger.warning("ensure_notifications: %s", e)
        return False


def core_pid() -> int:
    """pid ядра, запущенного клиентом (0 — нет)."""
    if not _available():
        return 0
    try:
        from java import jclass  # type: ignore

        return int(jclass(SERVICE_CLASS).getCorePid())
    except Exception as e:
        logger.debug("core_pid: %s", e)
        return 0


def set_core_pid(pid: int) -> None:
    if not _available():
        return
    try:
        from java import jclass  # type: ignore

        jclass(SERVICE_CLASS).setCorePid(int(pid))
    except Exception as e:
        logger.debug("set_core_pid: %s", e)


def set_secure(secure: bool) -> None:
    """FLAG_SECURE: запрет скриншотов/записи экрана для окна приложения."""
    if not _available():
        return
    try:
        from java import jclass  # type: ignore

        jclass(SERVICE_CLASS).setSecure(bool(secure))
    except Exception as e:
        logger.debug("set_secure: %s", e)


def is_screen_interactive() -> bool:
    """True, если экран включён и разблокирован (на десктопе — всегда True)."""
    if not _available():
        return True
    try:
        from java import jclass  # type: ignore

        return bool(jclass(SERVICE_CLASS).isScreenInteractive())
    except Exception as e:
        logger.debug("is_screen_interactive: %s", e)
        return True


def vibrate(duration_ms: int = 12) -> None:
    """Короткая вибрация-подтверждение (порог свайпа)."""
    if not _available():
        return
    try:
        from java import jclass  # type: ignore

        context = _context()
        vibrator = context.getSystemService("vibrator")
        if vibrator is None:
            return
        sdk = int(jclass("android.os.Build$VERSION").SDK_INT)
        if sdk >= 26:
            effect = jclass("android.os.VibrationEffect").createOneShot(
                int(duration_ms), -1
            )
            vibrator.vibrate(effect)
        else:
            vibrator.vibrate(int(duration_ms))
    except Exception as e:
        logger.debug("vibrate: %s", e)


def copy_to_clipboard(text: str) -> bool:
    """Положить текст в системный буфер обмена Android.

    WebView без user-gesture не даёт navigator.clipboard, поэтому копирование
    идёт через ClipboardManager из Python.
    """
    if not _available():
        return False
    try:
        from java import jclass  # type: ignore

        context = _context()
        manager = context.getSystemService("clipboard")
        if manager is None:
            return False
        clip = jclass("android.content.ClipData").newPlainText("Obxod-BOX", text)
        manager.setPrimaryClip(clip)
        return True
    except Exception as e:
        logger.debug("copy_to_clipboard: %s", e)
        return False


def active_network() -> tuple[str | None, bool]:
    """Активная сеть Android: (имя транспорта, есть ли интернет).

    Имя транспорта (wifi/cellular/ethernet) нужно NetworkWatcher'у, чтобы
    отличить смену сети от простого «сеть есть».
    """
    if not _available():
        return None, False
    try:
        context = _context()
        cm = context.getSystemService("connectivity")
        if cm is None:
            return None, False
        network = cm.getActiveNetwork()
        if network is None:
            return None, False
        caps = cm.getNetworkCapabilities(network)
        if caps is None:
            return None, False
        # NetworkCapabilities.NET_CAPABILITY_INTERNET == 12.
        # Внимание: 1 — это NET_CAPABILITY_SUPL (есть только у cellular),
        # из-за него Wi-Fi ошибочно считался «нет сети».
        if not caps.hasCapability(12):
            return None, False
        # NetworkCapabilities.TRANSPORT_*: CELLULAR=0, WIFI=1, ETHERNET=3.
        if caps.hasTransport(1):
            name = "wifi"
        elif caps.hasTransport(0):
            name = "cellular"
        elif caps.hasTransport(3):
            name = "ethernet"
        else:
            name = "android"
        return name, True
    except Exception as e:
        logger.debug("active_network: %s", e)
        return None, False


def is_metered() -> bool | None:
    """True если активная сеть лимитная (metered), False если безлимит.

    None — платформа не Android / не удалось определить. На лимитных
    сетях не держим отдельное соединение для пинга в уведомлении, чтобы
    не жечь трафик и батарею.
    """
    if not _available():
        return None
    try:
        context = _context()
        cm = context.getSystemService("connectivity")
        if cm is None:
            return None
        network = cm.getActiveNetwork()
        if network is None:
            return None
        caps = cm.getNetworkCapabilities(network)
        if caps is None:
            return None
        # NET_CAPABILITY_NOT_METERED == 11
        return not bool(caps.hasCapability(11))
    except Exception as e:
        logger.debug("is_metered: %s", e)
        return None


def pause_requested_at() -> int:
    """Момент последнего запроса паузы (мс) или 0."""
    if not _available():
        return 0
    try:
        from java import jclass  # type: ignore

        return int(jclass(SERVICE_CLASS).getPauseRequestedAt())
    except Exception as e:
        logger.debug("pause_requested_at: %s", e)
        return 0


def resume_requested_at() -> int:
    """Момент последнего запроса «продолжить» (мс) или 0."""
    if not _available():
        return 0
    try:
        from java import jclass  # type: ignore

        return int(jclass(SERVICE_CLASS).getResumeRequestedAt())
    except Exception as e:
        logger.debug("resume_requested_at: %s", e)
        return 0


def stop_requested_at() -> int:
    """Момент последнего запроса «отключить» из уведомления (мс) или 0."""
    if not _available():
        return 0
    try:
        from java import jclass  # type: ignore

        return int(jclass(SERVICE_CLASS).getStopRequestedAt())
    except Exception as e:
        logger.debug("stop_requested_at: %s", e)
        return 0


def _send_action(action: str, extras: dict | None = None) -> None:
    if not _available():
        return
    # startForegroundService без последующего startForeground() роняет
    # приложение, поэтому служебные действия шлём только живому сервису.
    if action != ACTION_START and not is_alive():
        return
    try:
        from java import jclass  # type: ignore

        context = _context()
        intent = jclass("android.content.Intent")(context, jclass(SERVICE_CLASS))
        intent.setAction(action)
        for key, value in (extras or {}).items():
            if isinstance(value, int):
                intent.putExtra(key, int(value))
            else:
                intent.putExtra(key, str(value))
        try:
            context.startService(intent)
        except Exception as e:
            # startForegroundService здесь опасен: без последующего
            # startForeground() система уронит приложение. Сервис в фоне
            # всё равно не должен получать служебные команды.
            logger.debug("send_action %s: startService failed: %s", action, e)
    except Exception as e:
        logger.debug("send_action %s: %s", action, e)


def release_tun() -> None:
    """Снимает TUN-интерфейс, оставляя сервис живым.

    Без читателя TUN копит пакеты, и все соединения приложения «висят».
    """
    _send_action(ACTION_RELEASE_TUN)


def set_state_text(text: str) -> None:
    """Текст состояния в уведомлении («Переподключение...»)."""
    _send_action(ACTION_STATE, {"state": text})


def update_notification(
    title: str,
    up: int,
    down: int,
    speed_up: int = 0,
    speed_down: int = 0,
    *,
    content: str | None = None,
    subtext: str | None = None,
    body: str | None = None,
    icon: str | None = None,
    show_pause: bool = True,
    show_disconnect: bool = True,
    stats: str | None = None,
) -> None:
    """Обновляет текст уведомления: название конфига, скорость и объём.

    Флаг паузы здесь не передаётся: им владеет только сервис, иначе
    устаревшее значение из Python снова ставило бы паузу.
    """
    if not _available():
        return
    extras: dict = {
        "title": title,
        "up": int(up),
        "down": int(down),
        "speedUp": int(speed_up),
        "speedDown": int(speed_down),
        "showPause": 1 if show_pause else 0,
        "showDisconnect": 1 if show_disconnect else 0,
    }
    if content is not None:
        extras["content"] = content
    if subtext is not None:
        extras["subtext"] = subtext
    if body is not None:
        extras["body"] = body
    if icon:
        extras["icon"] = icon
    if stats is not None:
        extras["stats"] = stats
    _send_action(ACTION_UPDATE, extras)


async def wait_for_fd(timeout: float = 30.0) -> int:
    """Ждёт, пока сервис создаст интерфейс, и возвращает fd.

    Асинхронно: time.sleep здесь заблокировал бы event loop и заморозил UI.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        fd = tun_fd()
        if fd >= 0:
            return fd
        await asyncio.sleep(0.1)
    return -1


def core_env(base: dict | None = None) -> dict:
    """Окружение для ядра: XRAY_TUN_FD, если TUN уже создан."""
    env = dict(base or os.environ)
    fd = tun_fd()
    if fd >= 0:
        env["XRAY_TUN_FD"] = str(fd)
    return env
