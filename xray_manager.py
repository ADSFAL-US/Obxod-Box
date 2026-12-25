"""Xray process manager.

CROSS-PLATFORM NOTES:
- Desktop (Win/Linux/macOS): supervisor + local xray binary; TUN via wintun (Win) or native tun (Linux).
- Android: VpnService / leave TUN to OS; start/stop via IPC, not wintun.
- iOS: NetworkExtension packet tunnel; binary packaging differs (no detached supervisor process).
"""

# CROSS-PLATFORM: desktop supervisor+xray; Android VpnService; iOS NetworkExtension — see platform_info.py

import asyncio
import atexit
import base64
import copy
import json
import logging
import os
import random
import re
import shutil
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Any
from pathlib import Path

import app_paths
import android_vpn
from net_utils import (
    SUPPORTED_XRAY_VERSIONS,
    apply_mode_to_config,
    apply_proxy_security,
    apply_routing_to_config,
    apply_transport_compat,
    download_geofiles,
    download_wintun,
    download_xray,
    download_xray_version,
    ensure_proxy_inbound,
    ensure_stats_api,
    pick_proxy_port,
    is_admin,
    load_routing_set,
    xray_binary_name,
)
from xray_errors import describe_exit_code

logger = logging.getLogger(__name__)

CORE_VERSION_RE = re.compile(r"^Xray\s+(\S+)", re.MULTILINE)
CORE_CACHE_DIRNAME = "cores"
RUNTIME_CONFIG_DUMP = "last-runtime-config.json"
RUNTIME_META_DUMP = "last-runtime-meta.json"


def probe_core_version(exe_path: Path, timeout: float = 5.0) -> str | None:
    """Версия бинаря Xray (`xray version`), либо None."""
    from platform_info import is_mobile

    if is_mobile():
        return None
    try:
        result = subprocess.run(
            [str(exe_path), "version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=(
                subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            ),
        )
    except Exception as e:
        logger.debug("probe_core_version(%s): %s", exe_path, e)
        return None
    match = CORE_VERSION_RE.search(result.stdout or "")
    return match.group(1) if match else None

DEFAULT_XRAY_CFG = {
    "loglevel": "warning",
    "log_rotate_minutes": 10,
}

STATUS_STOPPED = "stopped"
STATUS_STOPPING = "stopping"
STATUS_STARTING = "starting"
STATUS_RUNNING = "running"
STATUS_ERROR = "error"
STATUS_NETWORK_DOWN = "network_down"
STATUS_PAUSED = "paused"

_SKIP_INBOUND_PROTOS = {"dokodemo-door", "tunnel", "dns"}

PING_PORT_RANGE: tuple[int, int] = (20000, 40000)
PING_USER_AGENT = "obxod-box/ping"
PING_INBOUND_TAG = "obxod-ping-in"

# Пинг должен измерять задержку туннеля, а не установку соединений.
# Поэтому первый запрос прогревает соединение (CONNECT/TLS/DNS на выходе),
# а замеры идут по этому же keep-alive сокету: один запрос — один RTT.
# Из нескольких замеров берём медиану, чтобы выброс не портил цифру.
PING_WARMUP_ATTEMPTS = 3
PING_SAMPLES = 5
PING_SAMPLE_PAUSE = 0.15

# XDRIVE поднимает туннель заметно дольше остальных транспортов: сессия
# устанавливается через внешнее хранилище и первые запросы ещё «холодные».
# Поэтому для него держим прогрев не меньше этого времени, иначе в медиану
# попадёт завышенный RTT.
XDRIVE_WARMUP_EXTRA_SECONDS = 10.0

PING_METHODS = ("http", "tcp", "icmp")
PING_MEASURES = ("response", "handshake")
PING_AGGREGATES = ("median", "mean", "max")

# Порог зелёного в UI. По нему же нормируется score сервера.
# Пороги намеренно мягкие: реальный туннель почти всегда даёт всплески,
# и красным должен становиться только явно плохой сервер.
PING_GREEN_MS = 120.0
PING_GREEN_JITTER_MS = 40.0

MAX_LOG_SIZE_BYTES = 5 * 1024 * 1024
KEEP_TAIL_BYTES    = 512 * 1024

SUPERVISOR_READY_TIMEOUT = 6.0
SUPERVISOR_POLL_INTERVAL = 0.15
SUPERVISOR_CMD_TIMEOUT   = 4.0
SUPERVISOR_PORT_RANGE    = (45000, 55000)
SUPERVISOR_SCRIPT_NAME   = "xray_supervisor.py"


def _extract_inbound_ports(config: dict) -> list[int]:
    ports: list[int] = []
    for ib in config.get("inbounds", []) or []:
        proto = (ib.get("protocol") or "").lower()
        if proto in _SKIP_INBOUND_PROTOS or proto == "tun":
            continue
        port = ib.get("port")
        if isinstance(port, int):
            ports.append(port)
        elif isinstance(port, str):
            m = re.match(r"(\d+)", port)
            if m:
                ports.append(int(m.group(1)))
    return ports


def _has_tun(config: dict) -> bool:
    for ib in config.get("inbounds", []) or []:
        if (ib.get("protocol") or "").lower() == "tun":
            return True
    return False


def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _proxy_auth_header(username: str, password: str) -> str:
    """Заголовок Basic-авторизации для локального прокси."""
    token = base64.b64encode(
        f"{username}:{password}".encode("utf-8")
    ).decode("ascii")
    return f"Proxy-Authorization: Basic {token}\r\n"


class _AdoptedCore:
    """Ядро, запущенное прошлым процессом клиента.

    После выгрузки клиента из памяти Xray остаётся жить (его держит
    VpnService). При повторном открытии мы не можем получить Popen, но
    можем управлять процессом по pid — этого достаточно для stop/status.
    """

    def __init__(self, pid: int):
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self.returncode = self.returncode if self.returncode is not None else -1
            return self.returncode
        except PermissionError:
            return None
        return None

    def terminate(self) -> None:
        try:
            os.kill(self.pid, signal.SIGTERM)
        except OSError as e:
            logger.debug("adopted terminate: %s", e)

    def kill(self) -> None:
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError as e:
            logger.debug("adopted kill: %s", e)

    def wait(self, timeout: float | None = None) -> int:
        deadline = time.monotonic() + (timeout or 5.0)
        while time.monotonic() < deadline:
            if self.poll() is not None:
                return self.returncode or 0
            time.sleep(0.05)
        return self.returncode or 0


def _find_free_port() -> int | None:
    lo, hi = PING_PORT_RANGE
    start = random.randint(lo, max(lo, hi - 200))
    order = list(range(start, hi)) + list(range(lo, start))
    for port in order:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    return None


def _pick_supervisor_port() -> int:
    lo, hi = SUPERVISOR_PORT_RANGE
    return random.randint(lo, hi)


def normalize_ping_options(options: dict | None) -> dict:
    """Приводит настройки пинга к безопасным значениям."""
    opts = dict(options or {})

    method = str(opts.get("method") or "http").lower()
    if method not in PING_METHODS:
        method = "http"
    measure = str(opts.get("measure") or "response").lower()
    if measure not in PING_MEASURES:
        measure = "response"
    aggregate = str(opts.get("aggregate") or "median").lower()
    if aggregate not in PING_AGGREGATES:
        aggregate = "median"

    def clamp(value, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(value)))
        except (TypeError, ValueError):
            return lo

    return {
        "method": method,
        "measure": measure,
        "aggregate": aggregate,
        "warmup": bool(opts.get("warmup", True)),
        "warmup_count": clamp(opts.get("warmup_count", PING_WARMUP_ATTEMPTS), 0, 20),
        "samples": clamp(opts.get("samples", PING_SAMPLES), 1, 20),
    }


def build_ping_stats(samples: list[float], sent: int, opts: dict) -> dict:
    """Считает итоговые метрики из успешных замеров.

    Для оценки сервера берём устойчивые метрики: «пик» (второй по величине
    замер) вместо абсолютного максимума и медианный джиттер. Одиночный
    случайный выброс (GC, ретрай на стороне сервера) не должен превращать
    рабочий сервер в «красный».
    """
    samples = [max(0.0, float(s)) for s in samples]
    if not samples:
        raise RuntimeError("Нет успешных замеров пинга")

    aggregate = opts.get("aggregate", "median")
    if aggregate == "mean":
        value = statistics.fmean(samples)
    elif aggregate == "max":
        value = max(samples)
    else:
        value = statistics.median(samples)

    diffs = [abs(samples[i] - samples[i - 1]) for i in range(1, len(samples))]
    if len(diffs) >= 3:
        jitter = statistics.median(diffs)
    elif diffs:
        jitter = statistics.fmean(diffs)
    else:
        jitter = 0.0

    ordered = sorted(samples)
    # Устойчивый «пик»: второй по величине замер. Один случайный выброс
    # (GC, ретрай на сервере) не должен делать сервер красным, но
    # систематически высокий пинг по-прежнему виден.
    peak = ordered[-2] if len(ordered) >= 4 else ordered[-1]

    sent = max(int(sent), len(samples))
    return {
        "ms": max(1, int(round(value))),
        "samples": [round(s, 1) for s in samples],
        "received": len(samples),
        "sent": sent,
        "min": max(1, int(round(min(samples)))),
        "max": max(1, int(round(max(samples)))),
        "peak": max(1, int(round(peak))),
        "jitter": round(jitter, 1),
        "method": opts.get("method", "http"),
        "measure": opts.get("measure", "response"),
        "aggregate": aggregate,
    }


def _outbound_server_address(xray_config: dict) -> str | None:
    for ob in xray_config.get("outbounds") or []:
        proto = str(ob.get("protocol") or "").lower()
        if proto in ("freedom", "blackhole", "dns"):
            continue
        settings = ob.get("settings") or {}
        for vnext in settings.get("vnext") or []:
            addr = vnext.get("address")
            if addr:
                return str(addr)
        for server in settings.get("servers") or []:
            addr = server.get("address")
            if addr:
                return str(addr)
    return None


def _outbound_transport(xray_config: dict) -> str:
    """Транспорт (streamSettings.network) основного outbound-а."""
    for ob in xray_config.get("outbounds") or []:
        proto = str(ob.get("protocol") or "").lower()
        if proto in ("freedom", "blackhole", "dns"):
            continue
        stream = ob.get("streamSettings") or {}
        return str(stream.get("network") or stream.get("method") or "tcp").lower()
    return "tcp"


def _outbound_server_port(xray_config: dict) -> int | None:
    for ob in xray_config.get("outbounds") or []:
        proto = str(ob.get("protocol") or "").lower()
        if proto in ("freedom", "blackhole", "dns"):
            continue
        settings = ob.get("settings") or {}
        for vnext in settings.get("vnext") or []:
            port = vnext.get("port")
            if isinstance(port, int):
                return port
        for server in settings.get("servers") or []:
            port = server.get("port")
            if isinstance(port, int):
                return port
    return None


def _icmp_echo(host: str, count: int, timeout: float) -> tuple[list[float], int, Exception | None]:
    """ICMP echo через системный ping. Время берём из ответа утилиты."""
    samples: list[float] = []
    last_error: Exception | None = None
    sent = 0
    wait_ms = max(1000, int(timeout * 1000))
    for index in range(max(1, count)):
        sent += 1
        if sys.platform == "win32":
            cmd = ["ping", "-n", "1", "-w", str(wait_ms), host]
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        else:
            cmd = ["ping", "-c", "1", "-W", str(max(1, int(timeout))), host]
            flags = 0
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 3,
                creationflags=flags,
                check=False,
            )
        except Exception as exc:
            last_error = exc
            continue
        match = re.search(r"time[=<]\s*(\d+(?:[.,]\d+)?)\s*ms", result.stdout, re.I)
        if not match:
            last_error = RuntimeError(result.stdout.strip()[:200] or "нет ответа")
            continue
        samples.append(float(match.group(1).replace(",", ".")))
        if index + 1 < count:
            time.sleep(PING_SAMPLE_PAUSE)
    return samples, sent, last_error


def _pythonw_or_python() -> str:
    if sys.platform != "win32":
        return sys.executable
    exe = Path(sys.executable)
    if exe.name.lower() in ("python.exe", "python"):
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.exists():
            return str(pythonw)
    return str(exe)


class _PingSession:
    """Keep-alive HTTP-соединение через локальный Xray-прокси.

    Задержка туннеля — это один round-trip «запрос → ответ». Если мерить
    каждый запрос на новом соединении, в цифру попадают TCP-хендшейк до
    выхода, CONNECT-ответ прокси и полный TLS-handshake, из-за чего пинг
    завышается в разы (типично 2–3x). Поэтому рукопожатие делается один раз
    в connect() (не в зачёт), а request() меряет только обмен по уже
    прогретому пути. Тело ответа дочитывается, чтобы следующий замер шёл
    по чистому сокету.
    """

    MAX_DRAIN_BYTES = 256 * 1024
    MAX_HEAD_BYTES = 64 * 1024

    def __init__(self, proxy_port: int, url: str, timeout: float,
                 auth_header: str = ""):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Некорректный ping-URL: {url!r}")
        self.proxy_port = proxy_port
        self.auth_header = auth_header
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.target_port = parsed.port or (443 if self.scheme == "https" else 80)
        self.path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""

    def close(self) -> None:
        sock, self._sock = self._sock, None
        self._buf = b""
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                logger.debug("_PingSession.close: %s", exc)

    def connect(self) -> None:
        """TCP + CONNECT + TLS. Время этого шага в пинг не попадает."""
        self.close()
        sock = socket.create_connection(("127.0.0.1", self.proxy_port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self._sock = sock
        self._buf = b""
        try:
            if self.scheme == "https":
                authority = f"{self.host}:{self.target_port}"
                sock.sendall(
                    (
                        f"CONNECT {authority} HTTP/1.1\r\n"
                        f"Host: {authority}\r\n"
                        f"{self.auth_header}"
                        "Proxy-Connection: keep-alive\r\n\r\n"
                    ).encode("ascii")
                )
                status, _ = self._read_head()
                if status != 200:
                    raise OSError(f"Xray отклонил CONNECT: HTTP {status}")
                self._sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=self.host
                )
                self._sock.settimeout(self.timeout)
                self._buf = b""
        except Exception:
            self.close()
            raise

    def request(self, measure: str = "response") -> float:
        """Шлёт GET и возвращает время ответа в мс.

        measure="response" — только обмен по прогретому соединению (пинг
        туннеля). measure="handshake" — вместе с установкой соединения
        (TCP/CONNECT/TLS), как его видит пользователь при первом запросе.
        """
        handshake = measure == "handshake"
        if handshake:
            t0 = time.perf_counter()
            self.connect()
        else:
            # Для замера «по туннелю» рукопожатие не должно попадать в цифру,
            # даже если прогрев выключен и сокета ещё нет.
            if self._sock is None:
                self.connect()
            t0 = time.perf_counter()
        status, headers = self._send_request()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not self._drain_body(status, headers):
            # Тело не дочитано — соединение грязное, следующий замер поднимет
            # новое (это не учитывается в пинге).
            self.close()
        if handshake:
            self.close()
        return elapsed_ms

    def _send_request(self) -> tuple[int, dict[bytes, bytes]]:
        if self.scheme == "https":
            target = self.path
        else:
            target = f"http://{self.host}:{self.target_port}{self.path}"
        head = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            f"{self.auth_header}"
            f"User-Agent: {PING_USER_AGENT}\r\n"
            "Accept: */*\r\n"
            "Accept-Encoding: identity\r\n"
            "Connection: keep-alive\r\n"
            "Cache-Control: no-cache\r\n\r\n"
        )
        self._sock.sendall(head.encode("ascii"))
        return self._read_head()

    def _recv_into_buf(self, limit: int) -> bool:
        chunk = self._sock.recv(65536)
        if not chunk:
            return False
        self._buf += chunk
        if len(self._buf) > limit:
            raise OSError("Ответ превысил допустимый размер")
        return True

    def _read_head(self) -> tuple[int, dict[bytes, bytes]]:
        while b"\r\n\r\n" not in self._buf:
            if not self._recv_into_buf(self.MAX_HEAD_BYTES):
                raise OSError("Соединение закрыто до получения ответа")
        head, _, self._buf = self._buf.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        try:
            status = int(lines[0].split(b" ")[1])
        except (IndexError, ValueError):
            raise OSError(f"Некорректный HTTP-ответ: {lines[0][:80]!r}")
        headers: dict[bytes, bytes] = {}
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            headers[name.strip().lower()] = value.strip()
        return status, headers

    def _drain_body(self, status: int, headers: dict[bytes, bytes]) -> bool:
        """Дочитывает тело, чтобы keep-alive соединение осталось чистым."""
        if status in (204, 304) or 100 <= status < 200:
            return True
        if headers.get(b"transfer-encoding", b"").lower() == b"chunked":
            return self._drain_chunked()
        raw_len = headers.get(b"content-length")
        if raw_len is None:
            return False
        try:
            length = int(raw_len)
        except ValueError:
            return False
        if length < 0 or length > self.MAX_DRAIN_BYTES:
            return False
        while len(self._buf) < length:
            if not self._recv_into_buf(self.MAX_DRAIN_BYTES + 65536):
                return False
        self._buf = self._buf[length:]
        return True

    def _drain_chunked(self) -> bool:
        drained = 0
        while True:
            while b"\r\n" not in self._buf:
                if not self._recv_into_buf(self.MAX_DRAIN_BYTES + 65536):
                    return False
            line, _, self._buf = self._buf.partition(b"\r\n")
            try:
                size = int(line.split(b";")[0].strip() or b"0", 16)
            except ValueError:
                return False
            if size == 0:
                while b"\r\n" not in self._buf:
                    if not self._recv_into_buf(self.MAX_DRAIN_BYTES + 65536):
                        return False
                _, _, self._buf = self._buf.partition(b"\r\n")
                return True
            drained += size
            if drained > self.MAX_DRAIN_BYTES:
                return False
            while len(self._buf) < size + 2:
                if not self._recv_into_buf(self.MAX_DRAIN_BYTES + 65536):
                    return False
            self._buf = self._buf[size + 2:]


class SupervisorClient:
    """Тонкий синхронный клиент для общения с supervisor-процессом."""

    def __init__(self, port: int, timeout: float = SUPERVISOR_CMD_TIMEOUT):
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()

    def _connect_locked(self) -> bool:
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=self.timeout)
            s.settimeout(self.timeout)
            self._sock = s
            return True
        except OSError:
            self._sock = None
            return False

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception as exc:
                logger.debug("_close_locked: %s", exc)
            self._sock = None

    def connect(self) -> bool:
        with self._lock:
            if self._sock is not None:
                return True
            return self._connect_locked()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _send(self, cmd: dict) -> dict:
        with self._lock:
            if self._sock is None:
                if not self._connect_locked():
                    return {"ok": False, "error": "connect failed"}
            try:
                self._sock.sendall(
                    (json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8")
                )
                buf = b""
                while b"\n" not in buf:
                    chunk = self._sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("connection closed")
                    buf += chunk
                line = buf.split(b"\n", 1)[0]
                return json.loads(line.decode("utf-8"))
            except Exception as e:
                self._close_locked()
                return {"ok": False, "error": str(e)}

    def ping(self) -> bool:
        return bool(self._send({"cmd": "ping"}).get("ok"))

    def start(self, config: dict) -> dict:
        return self._send({"cmd": "start", "config": config})

    def stop(self) -> dict:
        return self._send({"cmd": "stop"})

    def restart(self, config: dict) -> dict:
        return self._send({"cmd": "restart", "config": config})

    def status(self) -> dict:
        return self._send({"cmd": "status"})

    def quit(self) -> dict:
        return self._send({"cmd": "quit"})


class ActiveTunnelPinger:
    """Долгоживущий замер пинга через уже запущенный локальный прокси.

    Одно keep-alive HTTP-соединение через активный туннель. Рукопожатие
    делается один раз; последующие замеры — только round-trip по готовому
    сокету. Это даёт актуальный пинг/джиттер для уведомления с минимальным
    оверхедом по батарее и трафику.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: _PingSession | None = None
        self._proxy_port: int | None = None
        self._url: str | None = None
        self._auth_header: str = ""
        self._timeout: float = 5.0
        self._samples: list[float] = []
        self._max_samples = 5
        self._last_result: dict | None = None
        self._last_error: str | None = None

    def reset(self) -> None:
        with self._lock:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception as exc:
                    logger.debug("ActiveTunnelPinger.reset close: %s", exc)
            self._session = None
            self._proxy_port = None
            self._url = None
            self._auth_header = ""
            self._samples = []
            self._last_result = None
            self._last_error = None

    def configure(
        self,
        proxy_port: int,
        url: str,
        timeout: float = 5.0,
        auth_header: str = "",
    ) -> None:
        with self._lock:
            same = (
                self._session is not None
                and self._proxy_port == int(proxy_port)
                and self._url == url
                and self._auth_header == (auth_header or "")
            )
            if same:
                self._timeout = float(timeout)
                if self._session is not None:
                    self._session.timeout = self._timeout
                return
            if self._session is not None:
                try:
                    self._session.close()
                except Exception as exc:
                    logger.debug("ActiveTunnelPinger.configure close: %s", exc)
            self._session = None
            self._proxy_port = int(proxy_port)
            self._url = url
            self._timeout = float(timeout)
            self._auth_header = auth_header or ""
            self._samples = []
            self._last_result = None
            self._last_error = None

    def measure(self) -> dict | None:
        """Один замер по keep-alive соединению. None при ошибке."""
        with self._lock:
            if self._proxy_port is None or not self._url:
                self._last_error = "not configured"
                return None
            try:
                if self._session is None:
                    self._session = _PingSession(
                        self._proxy_port,
                        self._url,
                        self._timeout,
                        self._auth_header,
                    )
                ms = self._session.request("response")
            except Exception as exc:
                self._last_error = str(exc)
                logger.debug("ActiveTunnelPinger.measure: %s", exc)
                if self._session is not None:
                    try:
                        self._session.close()
                    except Exception:
                        pass
                self._session = None
                return None

            self._samples.append(float(ms))
            if len(self._samples) > self._max_samples:
                self._samples = self._samples[-self._max_samples:]
            samples = list(self._samples)
            opts = {"aggregate": "median", "method": "http", "measure": "response"}
            try:
                result = build_ping_stats(samples, len(samples), opts)
            except Exception as exc:
                self._last_error = str(exc)
                return None
            self._last_result = result
            self._last_error = None
            return result

    @property
    def last_result(self) -> dict | None:
        with self._lock:
            return dict(self._last_result) if self._last_result else None

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error


class XrayManager:  # pylint: disable=too-many-public-methods
    def __init__(self, app):
        self.app = app
        self.cfg_path = app_paths.config_dir() / "x-ray_conf.json"
        self.logs_dir = app_paths.logs_dir()
        self.bin_dir = app_paths.bin_dir()
        self.geo_dir = app_paths.geo_dir()

        self.log_file = self.logs_dir / "x-ray.log"
        self.supervisor_log_file = self.logs_dir / "supervisor.log"
        self.xray_exe = self.bin_dir / xray_binary_name()
        self.cores_dir = self.bin_dir / CORE_CACHE_DIRNAME
        self._core_version: str | None = None

        self._config: dict = {}
        self._cleaner_task: asyncio.Task | None = None
        self._ready_task: asyncio.Task | None = None

        # ── Supervisor ──
        self._supervisor_proc: subprocess.Popen | None = None
        self._supervisor_client: SupervisorClient | None = None
        self._supervisor_port: int = 0
        # Android: ядро запускается напрямую, без supervisor.
        self._android_proc: subprocess.Popen | None = None
        self._android_stderr = None

        self._status: str = STATUS_STOPPED
        self._status_message: str = ""
        self._current_inbound_ports: list[int] = []
        self._current_mode: str = ""
        self._current_had_tun: bool = False
        self._runtime_config: dict = {}
        self._last_exit_code: int | None = None
        # Порт локального прокси (может отличаться от 10808, если тот занят).
        self.proxy_port: int = 10808
        self._api_port: int = 10809
        # На Unix-платформах API слушает unix-сокет, а не TCP-порт.
        self._api_socket: str | None = None

        self._last_raw_config: dict | None = None
        self.active_pinger = ActiveTunnelPinger()

        # Event loop, к которому привязан менеджер.
        # Нужен, чтобы запускать/отменять asyncio-задачи из рабочих потоков
        # (start/stop часто вызываются через asyncio.to_thread).
        self._loop_ref: asyncio.AbstractEventLoop | None = None

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.load_config()

        atexit.register(self._shutdown_supervisor)

    # ------------------------------------------------------------------
    # Event loop plumbing
    # ------------------------------------------------------------------
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """MainWindow вызывает после инициализации loop'а."""
        self._loop_ref = loop

    def _schedule_on_loop(self, fn) -> None:
        """Выполнить fn на event loop'е. Если мы уже на нём — синхронно."""
        try:
            asyncio.get_running_loop()
            fn()
            return
        except RuntimeError:
            pass
        loop = self._loop_ref
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(fn)
                return
            except RuntimeError:
                pass
        logger.warning(
            "XrayManager: нет активного loop для %s",
            getattr(fn, "__name__", fn),
        )

    # ------------------------------------------------------------------
    # Конфиг
    # ------------------------------------------------------------------
    def load_config(self) -> dict:
        if self.cfg_path.exists():
            try:
                self._config = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            except Exception as e:
                logger.error("Не удалось прочитать %s: %s", self.cfg_path, e)
                self._config = dict(DEFAULT_XRAY_CFG)
        else:
            self._config = dict(DEFAULT_XRAY_CFG)
            self.save_config()
        return self._config

    def save_config(self) -> None:
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text(
            json.dumps(self._config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def set_loglevel(self, level: str) -> None:
        if self._config.get("loglevel") == level:
            return
        self._config["loglevel"] = level
        self.save_config()
        logger.info("Xray loglevel → %s (применится при следующем старте)", level)

    def set_log_rotate_minutes(self, minutes: int) -> None:
        minutes = max(1, int(minutes))
        if self._config.get("log_rotate_minutes") == minutes:
            return
        self._config["log_rotate_minutes"] = minutes
        self.save_config()
        logger.info("Xray log_rotate_minutes → %d", minutes)

    # ------------------------------------------------------------------
    # Подготовка бинарей
    # ------------------------------------------------------------------
    def ensure_xray_exe(self) -> Path:
        """Гарантирует, что bin/xray.exe соответствует config.xray_version."""
        from platform_info import is_mobile

        if is_mobile():
            return self._ensure_android_core()
        selected = self.app.config.get("xray_version")
        if self.xray_exe.exists():
            if not selected:
                return self.xray_exe
            installed = self.get_core_version()
            if installed is None or installed == selected:
                return self.xray_exe
            logger.info(
                "Версия ядра %s не совпадает с выбранной %s — ставлю нужную",
                installed, selected,
            )
            return self.install_core(selected)
        logger.info("%s не найден, скачиваю...", self.xray_exe.name)
        if selected:
            return self.install_core(selected)
        path = download_xray(self.bin_dir)
        self.xray_exe = path
        self._core_version = None
        return path

    def get_core_version(self) -> str | None:
        """Версия активного бинаря (кэшируется в памяти)."""
        from platform_info import is_mobile

        if is_mobile():
            return self._android_core_version()
        if self._core_version is not None:
            return self._core_version
        if not self.xray_exe.exists():
            return None
        self._core_version = probe_core_version(self.xray_exe)
        return self._core_version

    # ------------------------------------------------------------------
    # Android: ядро из nativeLibraryDir (jniLibs)
    # ------------------------------------------------------------------
    @staticmethod
    def _android_native_lib_dir() -> Path | None:
        """Каталог, из которого Android разрешает exec (nativeLibraryDir)."""
        try:
            from java import jclass  # type: ignore

            activity = jclass("org.beeware.android.MainActivity").singletonThis
            info = activity.getApplicationInfo()
            return Path(str(info.nativeLibraryDir))
        except Exception as e:
            logger.warning("nativeLibraryDir недоступен: %s", e)
            return None

    def _android_core_candidates(self) -> list[tuple[str, Path]]:
        """Все встроенные ядра: [(версия, путь)] из libxray_<ver>.so."""
        lib_dir = self._android_native_lib_dir()
        if lib_dir is None or not lib_dir.exists():
            return []
        out: list[tuple[str, Path]] = []
        for path in sorted(lib_dir.glob("libxray_*.so")):
            raw = path.name[len("libxray_"):-len(".so")]
            version = raw.replace("_", ".")
            out.append((version, path))
        return out

    def _android_core_version(self) -> str | None:
        selected = self.app.config.get("xray_version")
        candidates = self._android_core_candidates()
        if not candidates:
            return None
        for version, _ in candidates:
            if version == selected:
                return version
        return candidates[0][0]

    def _ensure_android_core(self) -> Path:
        """Выбирает встроенное ядро из APK и возвращает путь к нему."""
        candidates = self._android_core_candidates()
        if not candidates:
            raise RuntimeError("Ядро Xray не встроено в эту сборку Android")
        selected = self.app.config.get("xray_version")
        for version, path in candidates:
            if version == selected:
                self.xray_exe = path
                self._core_version = version
                return path
        version, path = candidates[0]
        logger.info(
            "Выбранной версии %s нет в APK — использую встроенную %s",
            selected, version,
        )
        self.xray_exe = path
        self._core_version = version
        return path

    def _cached_core_path(self, version: str) -> Path:
        stem, suffix = os.path.splitext(xray_binary_name())
        return self.cores_dir / f"{stem}-{version}{suffix}"

    def install_core(self, version: str) -> Path:
        """Ставит bin/xray.exe нужной версии (из кеша или скачиванием)."""
        self.cores_dir.mkdir(parents=True, exist_ok=True)
        cached = self._cached_core_path(version)
        tmp = self.xray_exe.with_name(self.xray_exe.name + ".new")

        for attempt in (1, 2):
            if not cached.exists():
                download_xray_version(version, self.cores_dir)
            try:
                # Копия, а не перемещение: кеш должен пережить переключение,
                # иначе возврат к версии снова качал бы её из сети.
                shutil.copy2(cached, tmp)
                os.replace(tmp, self.xray_exe)
            except OSError as e:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Не удалось подменить {self.xray_exe}: {e}"
                ) from e
            self._core_version = None
            installed = self.get_core_version()
            if installed == version:
                logger.info("Ядро Xray переключено на %s", version)
                return self.xray_exe
            logger.warning(
                "После установки версия ядра %r вместо %r (попытка %d)",
                installed, version, attempt,
            )
            cached.unlink(missing_ok=True)
            if attempt == 2:
                raise RuntimeError(
                    f"Не удалось установить ядро Xray {version}: "
                    f"бинарник сообщает версию {installed!r}"
                )
        return self.xray_exe

    def prune_core_cache(self) -> None:
        """Удаляет из кеша версии вне SUPPORTED_XRAY_VERSIONS текущего клиента."""
        if not self.cores_dir.exists():
            return
        keep = set(SUPPORTED_XRAY_VERSIONS)
        selected = self.app.config.get("xray_version")
        if selected:
            keep.add(str(selected))
        pending = self.app.config.get("xray_version_pending_choice")
        if isinstance(pending, dict) and pending.get("current"):
            keep.add(str(pending["current"]))

        stem, suffix = os.path.splitext(xray_binary_name())
        prefix = f"{stem}-"
        for path in self.cores_dir.iterdir():
            if not path.is_file():
                continue
            name = path.name
            if not name.startswith(prefix) or (suffix and not name.endswith(suffix)):
                logger.debug("prune_core_cache: пропускаю %s", name)
                continue
            version = name[len(prefix):]
            if suffix:
                version = version[: -len(suffix)]
            if not re.fullmatch(r"\d+(?:\.\d+)+", version):
                logger.debug("prune_core_cache: имя не парсится как версия: %s", name)
                continue
            if version in keep:
                continue
            try:
                path.unlink()
                logger.info("prune_core_cache: удалено ядро %s", version)
            except OSError as e:
                logger.warning("prune_core_cache: не удалось удалить %s: %s", path, e)

    def set_core_version(self, version: str) -> None:
        """Останавливает Xray, ставит нужное ядро и сохраняет выбор."""
        if self.is_running:
            self.stop()
        self.install_core(version)
        self.app.config.set("xray_version", version)
        self.app.config.save()

    def update_geofiles(self) -> None:
        """Останавливает Xray и перекачивает geo-файлы."""
        if self.is_running:
            self.stop()
        download_geofiles(self.geo_dir, force=True)

    def ensure_geofiles(self) -> None:
        try:
            download_geofiles(self.geo_dir)
        except Exception as e:
            logger.warning("Не удалось подготовить geofiles: %s", e)

    # ------------------------------------------------------------------
    # Supervisor
    # ------------------------------------------------------------------
    def _supervisor_script_path(self) -> Path:
        return Path(__file__).resolve().parent / SUPERVISOR_SCRIPT_NAME

    def _spawn_supervisor(self) -> SupervisorClient:
        from platform_info import is_mobile

        if is_mobile():
            raise RuntimeError(
                "На Android supervisor недоступен: ядро запускается напрямую"
            )
        script = self._supervisor_script_path()
        if not script.exists():
            raise RuntimeError(f"Не найден {script}")

        launcher = _pythonw_or_python()

        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
            )

        last_err: Exception | None = None
        for _ in range(4):
            port = _pick_supervisor_port()
            args = [
                launcher, "-u", str(script),
                "--parent-pid", str(os.getpid()),
                "--port", str(port),
                "--xray-exe", str(self.xray_exe),
                "--cwd", str(self.bin_dir),
                "--geo-dir", str(self.geo_dir),
                "--log-file", str(self.supervisor_log_file),
            ]
            try:
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    close_fds=True,
                )
            except Exception as e:
                last_err = e
                continue

            client = SupervisorClient(port)
            deadline = time.monotonic() + SUPERVISOR_READY_TIMEOUT
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    last_err = RuntimeError(
                        f"supervisor exited early (code={proc.returncode})"
                    )
                    break
                if client.connect() and client.ping():
                    self._supervisor_proc = proc
                    self._supervisor_client = client
                    self._supervisor_port = port
                    logger.info(
                        "supervisor ready on 127.0.0.1:%d (pid=%d, launcher=%s)",
                        port, proc.pid, Path(launcher).name,
                    )
                    return client
                time.sleep(SUPERVISOR_POLL_INTERVAL)

            try:
                proc.kill()
            except Exception as exc:
                logger.debug("_spawn_supervisor: %s", exc)
            client.close()

        raise RuntimeError(f"Не удалось запустить supervisor: {last_err}")

    def _ensure_supervisor(self) -> SupervisorClient:
        client = self._supervisor_client
        if client is not None and client.ping():
            return client

        if self._supervisor_proc is not None and self._supervisor_proc.poll() is None:
            if client is not None:
                client.close()
            fresh = SupervisorClient(self._supervisor_port)
            if fresh.connect() and fresh.ping():
                self._supervisor_client = fresh
                logger.info("supervisor reconnected on port %d", self._supervisor_port)
                return fresh
            logger.warning("supervisor process alive but unresponsive — killing")
            try:
                self._supervisor_proc.kill()
                self._supervisor_proc.wait(timeout=2.0)
            except Exception as exc:
                logger.debug("_ensure_supervisor: %s", exc)

        self._supervisor_proc = None
        self._supervisor_client = None
        return self._spawn_supervisor()

    def _shutdown_supervisor(self) -> None:
        client = self._supervisor_client
        proc = self._supervisor_proc
        self._supervisor_client = None
        self._supervisor_proc = None

        if client is not None:
            try:
                client.quit()
            except Exception as exc:
                logger.debug("_shutdown_supervisor: %s", exc)
            client.close()

        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception as exc:
                    logger.debug("_shutdown_supervisor: %s", exc)
            except Exception as exc:
                logger.debug("_shutdown_supervisor: %s", exc)

    # ------------------------------------------------------------------
    # Сборка runtime-конфига
    # ------------------------------------------------------------------
    def _build_runtime_config(self, xray_config: dict) -> dict:
        from platform_info import is_mobile

        mobile = is_mobile()
        mode = str(self.app.config.mode or "proxy").lower()

        if mode in ("tun", "both"):
            if mobile:
                # Android: TUN создаёт VpnService, ядро читает его fd.
                if not android_vpn.is_established():
                    raise RuntimeError(
                        "VPN-интерфейс не создан: разрешите подключение в системе."
                    )
            elif not is_admin():
                if sys.platform == "win32":
                    raise RuntimeError(
                        "TUN-режим требует прав администратора. "
                        "Перезапустите приложение от имени администратора."
                    )
                raise RuntimeError(
                    "TUN-режим требует прав root. "
                    "Запустите: sudo ./start.sh  (или через pkexec)."
                )
            # Wintun — только Windows; на Linux/macOS Xray использует native TUN.
            if sys.platform == "win32":
                try:
                    dll_path = download_wintun(self.bin_dir)
                    logger.info("Использую wintun.dll: %s", dll_path)
                except RuntimeError as e:
                    raise RuntimeError(
                        f"Не удалось подготовить wintun.dll: {e}"
                    ) from e

        physical_iface = None
        if mode in ("tun", "both") and not mobile:
            physical_iface = self._get_physical_interface()
            logger.info("Физический интерфейс для outbound: %r", physical_iface)

        runtime = apply_mode_to_config(
            xray_config, mode, physical_iface=physical_iface, mobile=mobile
        )
        runtime = apply_transport_compat(runtime)

        # Без локального инбаунда ядру нечего слушать: UI не сможет
        # подключиться, а _await_ready будет ждать порт впустую.
        if mode in ("proxy", "both"):
            runtime = ensure_proxy_inbound(runtime)
            runtime = self._remap_busy_proxy_ports(runtime)

        # Счётчики трафика для уведомления VPN: ядро отдаёт их только через API.
        # На Unix-платформах (Linux/Android) API доступен только через
        # unix-сокет в приватном каталоге — TCP-порт слушать нельзя, иначе
        # любое локальное приложение может подключиться к gRPC.
        stats_ids = self._enabled_stats_ids()
        if os.name == "posix":
            self._api_socket = str(self.logs_dir / "xray-api.sock")
            self._api_port = 0
            runtime = ensure_stats_api(
                runtime, socket_path=self._api_socket, stats=stats_ids
            )
        else:
            self._api_socket = None
            self._api_port = pick_proxy_port(self.proxy_port + 1)
            runtime = ensure_stats_api(runtime, self._api_port, stats=stats_ids)

        routing_set = self.app.config.get("routing_set")
        if routing_set and self.app.config.get("routing_enabled", True):
            routing_dir = app_paths.routing_dir()
            preset = load_routing_set(routing_dir, routing_set)
            if preset:
                runtime = apply_routing_to_config(runtime, preset)
                logger.info(
                    "Применён пресет маршрутизации %r (%d правил)",
                    routing_set, len(preset.get("rules") or []),
                )
            else:
                logger.warning(
                    "Пресет %r не найден — работаю без маршрутизации", routing_set,
                )

        proxy_listen = str(self.app.config.get("proxy_listen", "127.0.0.1"))
        proxy_auth = bool(self.app.config.get("proxy_auth_enabled", True))
        proxy_user = str(self.app.config.get("proxy_username", "obxod"))
        proxy_pass = str(self.app.config.get("proxy_password", ""))
        runtime = apply_proxy_security(
            runtime,
            listen=proxy_listen,
            auth_enabled=proxy_auth,
            username=proxy_user,
            password=proxy_pass,
        )
        if mode in ("proxy", "both"):
            logger.info(
                "Прокси: listen=%s, auth=%s, user=%r",
                proxy_listen, "on" if proxy_auth else "off", proxy_user,
            )

        log_enabled = bool(self.app.config.get("xray_log_enabled", False))
        runtime["log"] = {
            "access": "none",
            "error": str(self.log_file.resolve()) if log_enabled else "",
            "loglevel": self._config.get("loglevel", "warning") if log_enabled else "none",
            "dnsLog": False,
        }
        self._current_mode = mode
        self._current_had_tun = _has_tun(runtime)
        return runtime

    def _enabled_stats_ids(self) -> list[str]:
        """Категории мониторинга, включённые в активном дизайне уведомления."""
        try:
            import notification_design

            design = notification_design.active_design(self.app.config)
            return notification_design.xray_stats.enabled_ids(design.get("stats"))
        except Exception as e:
            logger.debug("_enabled_stats_ids: %s", e)
            return ["state", "speed", "volume"]

    def _remap_busy_proxy_ports(self, runtime: dict) -> dict:
        """Переносит локальные прокси-инбаунды на свободный порт.

        На Android порт 10808 часто занят другим VPN-клиентом — ядро падает
        с «address already in use». Порт запоминается в self.proxy_port,
        чтобы UI показал актуальное значение.
        """
        from net_utils import PROXY_INBOUND_PROTOS, pick_proxy_port

        for ib in runtime.get("inbounds") or []:
            proto = (ib.get("protocol") or "").lower()
            if proto not in PROXY_INBOUND_PROTOS:
                continue
            port = ib.get("port")
            if not isinstance(port, int):
                continue
            if _port_open("127.0.0.1", port):
                new_port = pick_proxy_port(port)
                if new_port != port:
                    logger.info(
                        "Порт %s занят — прокси переедет на %s", port, new_port
                    )
                    ib["port"] = new_port
                    port = new_port
            self.proxy_port = port
            break
        return runtime

    def _get_physical_interface(self) -> str:
        """Имя активного физического интерфейса для autoOutboundsInterface."""
        if sys.platform == "win32":
            ps_command = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$physical = Get-NetAdapter -Physical "
                "-ErrorAction SilentlyContinue | Where-Object Status -eq 'Up'; "
                "$family = 'IPv4'; $prefix = '0.0.0.0/0'; "
                "$routes = @(Get-NetRoute -AddressFamily $family "
                "-DestinationPrefix $prefix -PolicyStore ActiveStore "
                "-ErrorAction SilentlyContinue); "
                "if (-not $routes) { $family = 'IPv6'; $prefix = '::/0'; "
                "$routes = @(Get-NetRoute -AddressFamily $family "
                "-DestinationPrefix $prefix -PolicyStore ActiveStore "
                "-ErrorAction SilentlyContinue) }; "
                "$route = $routes | Sort-Object { "
                "$_.RouteMetric + (Get-NetIPInterface -InterfaceIndex "
                "$_.InterfaceIndex -AddressFamily $family "
                "-ErrorAction SilentlyContinue).InterfaceMetric "
                "} | Select-Object -First 1; "
                "if ($route -and $physical) { "
                "$physical | Where-Object { $_.ifIndex -eq "
                "$route.InterfaceIndex } | Select-Object -First 1 "
                "-ExpandProperty Name }"
            )
            try:
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_command],
                    capture_output=True, encoding="utf-8", errors="replace",
                    timeout=5, check=False,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception as e:
                logger.exception("Не удалось проверить default route Windows")
                raise RuntimeError(
                    "Не удалось проверить сетевой маршрут Windows. "
                    "Отключите другие VPN и попробуйте снова."
                ) from e

            name = (result.stdout or "").strip()
            if result.returncode != 0:
                logger.warning(
                    "Проверка default route завершилась с кодом %s: %s",
                    result.returncode,
                    (result.stderr or "").strip(),
                )
                raise RuntimeError(
                    "Не удалось проверить сетевой маршрут Windows. "
                    "Отключите другие VPN и попробуйте снова."
                )
            if name and "\n" not in name and not any(ord(c) < 32 for c in name):
                return name

            logger.warning(
                "Default route Windows не соответствует единственному "
                "активному физическому адаптеру: %r",
                name,
            )
            raise RuntimeError(
                "Маршрут по умолчанию проходит через другой VPN или виртуальный "
                "адаптер. Отключите другие VPN и попробуйте снова."
            )

        # Linux / macOS: физический iface с default route (не TUN)
        try:
            from network_watcher import _probe_network
            st = _probe_network()
            if st.iface and st.is_up:
                return st.iface
            if st.iface:
                return st.iface
        except Exception as e:
            logger.debug("network_watcher probe for outbound: %s", e)

        if sys.platform.startswith("linux"):
            try:
                r = subprocess.run(
                    ["ip", "-4", "route", "show", "default"],
                    capture_output=True, text=True, timeout=3, check=False,
                )
                for line in (r.stdout or "").splitlines():
                    m = re.search(r"\bdev\s+(\S+)", line)
                    if not m:
                        continue
                    name = m.group(1)
                    if name.startswith(("lo", "tun", "tap", "wg", "docker", "br-", "veth", "obxod")):
                        continue
                    return name
            except Exception as e:
                logger.debug("ip route iface: %s", e)

        return "eth0"


    # ------------------------------------------------------------------
    # Ping-движок
    # ------------------------------------------------------------------
    def _build_ping_config(self, xray_config: dict, port: int) -> dict:
        cfg = copy.deepcopy(xray_config)
        cfg = apply_transport_compat(cfg)

        original_tag = None
        for ib in cfg.get("inbounds") or []:
            proto = (ib.get("protocol") or "").lower()
            if proto in ("socks", "http", "mixed"):
                original_tag = ib.get("tag")
                break

        cfg["inbounds"] = [{
            "tag": original_tag or PING_INBOUND_TAG,
            "listen": "127.0.0.1",
            "port": port,
            "protocol": "mixed",
            "settings": {"auth": "noauth", "udp": False},
            "sniffing": {"enabled": False},
        }]
        cfg["log"] = {
            "access": "none",
            "error": "",
            "loglevel": "error",
            "dnsLog": False,
        }
        return cfg

    def _spawn_ping_xray(self, xray_config: dict, timeout: float) -> tuple[subprocess.Popen, int]:
        self.ensure_xray_exe()

        env = os.environ.copy()
        env["XRAY_LOCATION_ASSET"] = str(self.geo_dir.resolve())

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW

        last_err: Exception | None = None
        for _ in range(4):
            port = _find_free_port()
            if port is None:
                raise RuntimeError("Нет свободных портов в диапазоне "
                                   f"{PING_PORT_RANGE[0]}–{PING_PORT_RANGE[1]}")

            cfg = self._build_ping_config(xray_config, port)
            cfg_json = json.dumps(cfg, ensure_ascii=False)

            try:
                proc = subprocess.Popen(
                    [str(self.xray_exe), "run", "-c", "stdin:"],
                    cwd=str(self.geo_dir),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
            except Exception as e:
                last_err = e
                continue

            try:
                if proc.stdin is not None:
                    proc.stdin.write(cfg_json)
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception as e:
                last_err = e
                try:
                    proc.kill()
                except Exception as exc:
                    logger.debug("_spawn_ping_xray: %s", exc)
                continue

            deadline = time.monotonic() + min(timeout, 8.0)
            ok = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if _port_open("127.0.0.1", port, timeout=0.25):
                    ok = True
                    break
                time.sleep(0.05)

            if ok:
                return proc, port

            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception as exc:
                logger.debug("_spawn_ping_xray: %s", exc)
            last_err = RuntimeError("Xray не поднял ping-порт")

        raise RuntimeError(f"Не удалось запустить ping-xray: {last_err}")

    def ping_config_sync(
        self,
        xray_config: dict,
        url: str,
        timeout: float,
        options: dict | None = None,
    ) -> dict:
        opts = normalize_ping_options(options)
        if opts["method"] in ("tcp", "icmp"):
            return self._ping_server_direct_sync(xray_config, opts, timeout)

        if not url.lower().startswith(("http://", "https://")):
            raise ValueError(f"Некорректный ping-URL: {url!r}")

        # XDRIVE требует длительного прогрева туннеля — добавляем время к
        # обычному warmup, иначе первые замеры будут завышены.
        warmup_extra = 0.0
        if _outbound_transport(xray_config) == "xdrive":
            warmup_extra = XDRIVE_WARMUP_EXTRA_SECONDS
            logger.debug(
                "Ping: транспорт xdrive — прогрев +%.0f c", warmup_extra
            )

        proc, port = self._spawn_ping_xray(xray_config, timeout)
        auth_header = ""
        if bool(self.app.config.get("proxy_auth_enabled", True)):
            user = str(self.app.config.get("proxy_username", "obxod"))
            pwd = str(self.app.config.get("proxy_password", ""))
            if user and pwd:
                auth_header = _proxy_auth_header(user, pwd)
        try:
            samples, sent, last_error = self._ping_http_samples(
                port, url, opts, timeout, warmup_extra, auth_header
            )
        finally:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception as exc:
                logger.debug("ping_config_sync: %s", exc)

        if not samples:
            raise RuntimeError(f"Все замеры пинга неудачны: {last_error}")
        return build_ping_stats(samples, sent, opts)

    # -- HTTP -----------------------------------------------------------
    def _ping_http_samples(
        self,
        port: int,
        url: str,
        opts: dict,
        timeout: float,
        warmup_extra: float = 0.0,
        auth_header: str = "",
    ) -> tuple[list[float], int, Exception | None]:
        session = _PingSession(port, url, timeout, auth_header)
        jumped = 0
        sent = 0
        last_error: Exception | None = None
        samples: list[float] = []
        measure = opts["measure"]
        try:
            if opts["warmup"] and opts["warmup_count"] > 0:
                self._warmup_ping_session(
                    session, opts["warmup_count"], timeout, warmup_extra
                )
                if measure == "handshake":
                    # Замеры с рукопожатием поднимают соединение заново —
                    # прогреваем только маршрут/DNS и отпускаем сокет.
                    session.close()

            for index in range(opts["samples"]):
                sent += 1
                try:
                    samples.append(session.request(measure))
                except Exception as exc:
                    last_error = exc
                    session.close()
                    # Сокет мог быть закрыт сервером по keep-alive: перед
                    # повтором греем заново, чтобы в замер не попал холодный
                    # handshake.
                    if measure == "response" and jumped < 1:
                        jumped += 1
                        try:
                            self._warmup_ping_session(
                                session, opts["warmup_count"], timeout, warmup_extra
                            )
                            # Повторный запрос тоже уходит в сеть — считаем его.
                            sent += 1
                            samples.append(session.request(measure))
                        except Exception as warm_exc:
                            last_error = warm_exc
                if index + 1 < opts["samples"]:
                    time.sleep(PING_SAMPLE_PAUSE)
        finally:
            session.close()
        return samples, sent, last_error

    # -- TCP / ICMP напрямую до сервера --------------------------------
    def _ping_server_direct_sync(self, xray_config: dict, opts: dict, timeout: float) -> dict:
        """Прямой TCP/ICMP до адреса сервера из конфига.

        Через туннель TCP честно не измерить: Xray отвечает на CONNECT
        раньше, чем устанавливается реальное соединение до цели. Поэтому
        tcp/icmp меряют сеть до самого сервера, а HTTP идёт через туннель.
        """
        host = _outbound_server_address(xray_config)
        if not host:
            raise RuntimeError("Не удалось определить адрес сервера в конфиге")
        port = _outbound_server_port(xray_config) or 443

        if opts["method"] == "icmp":
            samples, sent, last_error = _icmp_echo(host, opts["samples"], timeout)
            if not samples:
                raise RuntimeError(f"ICMP до {host} не отвечает: {last_error}")
        else:
            samples, sent, last_error = self._tcp_direct_samples(host, port, opts, timeout)
            if not samples:
                raise RuntimeError(f"TCP до {host}:{port} не отвечает: {last_error}")

        stats = build_ping_stats(samples, sent, opts)
        stats["target"] = f"{host}:{port}" if opts["method"] == "tcp" else host
        return stats

    @staticmethod
    def _tcp_direct_samples(
        host: str, port: int, opts: dict, timeout: float
    ) -> tuple[list[float], int, Exception | None]:
        if opts["warmup"] and opts["warmup_count"] > 0:
            for _ in range(opts["warmup_count"]):
                try:
                    with socket.create_connection((host, port), timeout=timeout):
                        pass
                except OSError as exc:
                    logger.debug("ping tcp warmup: %s", exc)
                time.sleep(PING_SAMPLE_PAUSE)

        samples: list[float] = []
        sent = 0
        last_error: Exception | None = None
        for index in range(opts["samples"]):
            sent += 1
            t0 = time.perf_counter()
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    pass
                samples.append((time.perf_counter() - t0) * 1000.0)
            except OSError as exc:
                last_error = exc
            if index + 1 < opts["samples"]:
                time.sleep(PING_SAMPLE_PAUSE)
        return samples, sent, last_error

    @staticmethod
    def _warmup_ping_session(
        session: "_PingSession",
        attempts: int = PING_WARMUP_ATTEMPTS,
        timeout: float = 5.0,
        min_duration: float = 0.0,
    ) -> None:
        """Доводит туннель до прогретого состояния.

        Первый connect() поднимает TCP/CONNECT/TLS до выхода и заодно
        прогревает DNS и маршрут; повторные запросы на том же соединении
        прогревают keep-alive на выходном узле. Пока хоть один запрос
        заметно медленнее последующих, продолжаем греть — иначе в медиану
        попадёт «холодный» RTT.

        min_duration задаёт минимальное время прогрева в секундах: для
        медленно поднимающихся транспортов (XDRIVE) стабильности мало —
        туннель должен ещё и «отстояться».
        """
        attempts = max(1, int(attempts))
        min_duration = max(0.0, float(min_duration))
        started = time.monotonic()
        # Жёсткий потолок, чтобы длинный прогрев не превратился в вечный цикл.
        # Без min_duration поведение прежнее: ровно `attempts` попыток.
        if min_duration > 0:
            max_attempts = attempts + int(min_duration / max(PING_SAMPLE_PAUSE, 0.01)) + 8
        else:
            max_attempts = attempts

        # На время прогрева разрешаем более длинный таймаут: медленный
        # транспорт (XDRIVE) может не успеть установить сессию за обычный
        # таймаут замера. После прогрева возвращаем исходный.
        original_timeout = session.timeout
        if min_duration > 0:
            session.timeout = max(original_timeout, min_duration)

        warmup_error: Exception | None = None
        prev: float | None = None
        attempt = 0
        try:
            while attempt < max_attempts:
                attempt += 1
                try:
                    elapsed = session.request()
                except Exception as exc:
                    warmup_error = exc
                    session.close()
                else:
                    warmup_error = None
                    stable = prev is not None and elapsed <= prev * 1.5
                    prev = elapsed
                    if (
                        stable
                        and attempt >= attempts
                        and (time.monotonic() - started) >= min_duration
                    ):
                        return
                if (
                    attempt >= attempts
                    and (time.monotonic() - started) >= min_duration
                ):
                    break
                time.sleep(PING_SAMPLE_PAUSE)
        finally:
            session.timeout = original_timeout

        if warmup_error is not None:
            raise RuntimeError(f"Прогрев туннеля не удался: {warmup_error}")

    # ------------------------------------------------------------------
    # Статус
    # ------------------------------------------------------------------
    def _adopt_android_core(self) -> bool:
        """Подхватывает ядро, оставшееся от прошлого процесса клиента.

        Клиент мог быть выгружен из памяти, а Xray продолжает работать под
        VpnService. Popen восстановить нельзя, но pid известен сервису —
        этого хватает, чтобы остановить ядро и показать статус.
        """
        if getattr(self, "_android_proc", None) is not None:
            return True
        pid = android_vpn.core_pid()
        if pid <= 0:
            return False
        adopted = _AdoptedCore(pid)
        if adopted.poll() is not None:
            android_vpn.set_core_pid(0)
            return False
        self._android_proc = adopted
        # Порты и режим берём из последнего сохранённого runtime-конфига,
        # а если дамп выключен — из минимальной меты без секретов.
        try:
            dump = self.logs_dir / RUNTIME_CONFIG_DUMP
            runtime = json.loads(dump.read_text(encoding="utf-8"))
            self._runtime_config = runtime
            self._current_inbound_ports = _extract_inbound_ports(runtime)
            self._current_had_tun = _has_tun(runtime)
            self._current_mode = str(self.app.config.mode or "proxy").lower()
        except Exception as e:
            logger.debug("adopt: не удалось прочитать runtime-конфиг: %s", e)
            try:
                meta = json.loads(
                    (self.logs_dir / RUNTIME_META_DUMP).read_text(encoding="utf-8")
                )
                self._current_inbound_ports = [
                    int(p) for p in meta.get("inbound_ports") or []
                ]
                self._current_had_tun = bool(meta.get("had_tun"))
                self._current_mode = str(meta.get("mode") or "proxy").lower()
            except Exception as e2:
                logger.debug("adopt: не удалось прочитать runtime-мету: %s", e2)
        logger.info("Подхвачено работающее ядро Xray (pid=%d)", pid)
        self._set_status(STATUS_RUNNING, "Xray работает")
        return True

    def _refresh(self) -> None:
        from platform_info import is_mobile

        if is_mobile():
            if getattr(self, "_android_proc", None) is None:
                self._adopt_android_core()
            proc = getattr(self, "_android_proc", None)
            if (
                proc is not None
                and proc.poll() is not None
                and self._status in (STATUS_RUNNING, STATUS_STARTING)
            ):
                rc = proc.returncode
                self._android_proc = None
                self._current_inbound_ports = []
                self._current_had_tun = False
                self._runtime_config = {}
                self._last_exit_code = rc
                # Ядро умерло — TUN без читателя заморозит соединения.
                android_vpn.release_tun()
                self._set_status(
                    STATUS_ERROR,
                    f"Соединение не установлено: {describe_exit_code(rc).status_message}",
                )
            return
        client = self._supervisor_client
        if client is None:
            return
        try:
            resp = client.status()
        except Exception:
            return
        if not resp.get("ok"):
            proc = self._supervisor_proc
            if (
                proc is not None
                and proc.poll() is not None
                and self._status in (STATUS_RUNNING, STATUS_STARTING)
            ):
                logger.warning(
                    "Supervisor завершился (exit=%s) — Xray больше не под контролем",
                    proc.returncode,
                )
                self._current_inbound_ports = []
                self._current_had_tun = False
                self._runtime_config = {}
                self._set_status(
                    STATUS_ERROR,
                    "Соединение разорвано: процесс-надзиратель Xray завершился",
                )
            return
        xray = resp.get("xray") or {}
        if xray.get("running"):
            return
        rc = xray.get("exit_code")
        if rc is None:
            return
        if self._status in (STATUS_STOPPED, STATUS_STOPPING, STATUS_ERROR):
            return
        logger.warning("Xray завершился (exit=%s)", rc)
        self._last_exit_code = int(rc)
        self._current_inbound_ports = []
        self._current_had_tun = False
        self._runtime_config = {}
        reason = describe_exit_code(rc)
        self._set_status(
            STATUS_ERROR,
            f"Соединение разорвано: {reason.status_message}",
        )

    @property
    def status(self) -> str:
        self._refresh()
        return self._status

    @property
    def status_message(self) -> str:
        return self._status_message

    @property
    def last_raw_config(self) -> dict | None:
        return self._last_raw_config

    @property
    def runtime_config(self) -> dict:
        """Актуальный runtime-конфиг Xray (для диагностики сети)."""
        return self._runtime_config

    @property
    def current_inbound_ports(self) -> list[int]:
        return list(self._current_inbound_ports)

    @property
    def current_mode(self) -> str:
        return self._current_mode

    @property
    def xray_status(self) -> dict:
        """Снимок состояния xray от supervisor'а: running/pid/exit_code."""
        from platform_info import is_mobile

        if is_mobile():
            proc = getattr(self, "_android_proc", None)
            if proc is None:
                return {"running": False, "pid": None, "exit_code": None}
            return {
                "running": proc.poll() is None,
                "pid": proc.pid,
                "exit_code": proc.returncode,
            }
        client = self._supervisor_client
        if client is None:
            return {}
        try:
            resp = client.status()
        except Exception:
            return {}
        if not resp.get("ok"):
            return {}
        return dict(resp.get("xray") or {})

    @property
    def xray_pid(self) -> int | None:
        pid = self.xray_status.get("pid")
        return int(pid) if isinstance(pid, int) else None

    def set_network_down(self) -> None:
        self._set_status(STATUS_NETWORK_DOWN, "Нет сети")

    def set_status_paused(self) -> None:
        """Пауза из уведомления: ядро остановлено, TUN снят."""
        self._set_status(STATUS_PAUSED, "Пауза")

    def _set_status(self, status: str, message: str = "") -> None:
        if self._status == status and self._status_message == message:
            return
        self._status = status
        self._status_message = message
        logger.info("Xray status: %s (%s)", status, message)

    # ------------------------------------------------------------------
    # Жизненный цикл
    # ------------------------------------------------------------------
    def start(self, xray_config: dict) -> None:
        self._refresh()
        if self.is_running:
            logger.warning("Xray уже запущен — повторный старт проигнорирован")
            return

        self.load_config()
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        try:
            self.ensure_xray_exe()
        except Exception as e:
            self._set_status(STATUS_ERROR, str(e))
            raise

        try:
            runtime = self._build_runtime_config(xray_config)
        except Exception as e:
            self._set_status(STATUS_ERROR, str(e))
            raise

        self._last_raw_config = dict(xray_config)
        self._runtime_config = runtime
        self._current_inbound_ports = _extract_inbound_ports(runtime)
        self._last_exit_code = None
        self._dump_runtime_config(runtime)

        try:
            old_size = self.log_file.stat().st_size if self.log_file.exists() else 0
            self.log_file.write_text("", encoding="utf-8")
            if old_size > 0:
                logger.info("Лог перед стартом был %d байт — очищен", old_size)
        except OSError:
            pass
        if not bool(self.app.config.get("xray_log_enabled", False)):
            self._remove_log_files()

        # Статус выставляем до общения с supervisor: интерфейс должен
        # показывать анимацию сразу, не ожидая ответа ядра.
        self._set_status(STATUS_STARTING, "Запуск Xray...")

        from platform_info import is_mobile

        if is_mobile():
            self._start_android(runtime)
            return

        try:
            client = self._ensure_supervisor()
        except Exception as e:
            self._set_status(STATUS_ERROR, f"supervisor start failed: {e}")
            raise

        resp = client.start(runtime)
        if not resp.get("ok"):
            msg = resp.get("error") or resp.get("message") or "start failed"
            self._set_status(STATUS_ERROR, f"Xray start failed: {msg}")
            raise RuntimeError(msg)

        logger.info(
            "Xray запущен через supervisor (mode=%s, TUN=%s, config=%d байт)",
            self._current_mode, self._current_had_tun,
            len(json.dumps(runtime, ensure_ascii=False)),
        )

        # Пост-старт (cleaner + ready-watcher) требует event loop.
        # Метод могут вызвать из to_thread → ставим задачи через loop.
        self._schedule_on_loop(self._post_start_on_loop)

    # ------------------------------------------------------------------
    # Android: прямой запуск ядра (без supervisor)
    # ------------------------------------------------------------------
    def _start_android(self, runtime: dict) -> None:
        """Запускает xray напрямую из nativeLibraryDir.

        Supervisor на Android недоступен (нет отдельного python-процесса),
        поэтому процессом управляет сам клиент.
        """
        self._android_stop_proc()
        self._cleanup_api_socket()
        env = os.environ.copy()
        env["XRAY_LOCATION_ASSET"] = str(self.geo_dir.resolve())
        pass_fds: tuple[int, ...] = ()
        if self._current_had_tun:
            fd = android_vpn.tun_fd()
            if fd < 0:
                raise RuntimeError("VPN-интерфейс не создан — TUN недоступен")
            env["XRAY_TUN_FD"] = str(fd)
            # Popen по умолчанию закрывает все fd, кроме 0-2: без pass_fds
            # ядро получает мёртвый номер и падает с exit=255.
            pass_fds = (fd,)
            logger.info("TUN: передаю ядру fd=%d", fd)
        cfg_json = json.dumps(runtime, ensure_ascii=False)
        try:
            stderr_file = open(self.logs_dir / "x-ray-stderr.log", "wb")
        except OSError:
            stderr_file = subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                [str(self.xray_exe), "run", "-c", "stdin:"],
                cwd=str(self.geo_dir),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                pass_fds=pass_fds,
            )
        except Exception as e:
            self._set_status(STATUS_ERROR, f"Не удалось запустить ядро: {e}")
            raise
        try:
            if proc.stdin is not None:
                proc.stdin.write(cfg_json)
                proc.stdin.flush()
                proc.stdin.close()
        except Exception as e:
            logger.warning("Не удалось передать конфиг ядру: %s", e)
            try:
                proc.kill()
            except Exception:
                pass
            self._set_status(STATUS_ERROR, f"Не удалось передать конфиг ядру: {e}")
            raise
        self._android_proc = proc
        self._android_stderr = stderr_file if stderr_file is not subprocess.DEVNULL else None
        android_vpn.set_core_pid(proc.pid)
        logger.info("Xray (Android) запущен напрямую, pid=%s", proc.pid)
        self._schedule_on_loop(self._post_start_on_loop)

    def _android_stop_proc(self) -> None:
        proc = getattr(self, "_android_proc", None)
        if proc is None:
            android_vpn.set_core_pid(0)
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        logger.warning("android stop: ядро не умерло после kill()")
        except Exception as e:
            # Ссылку не теряем: процесс ещё может быть жив, и его нужно
            # добить или «усыновить» при следующем запуске.
            logger.debug("android stop: %s", e)
            return
        self._android_proc = None
        android_vpn.set_core_pid(0)
        stderr_file = getattr(self, "_android_stderr", None)
        self._android_stderr = None
        if stderr_file is not None:
            try:
                stderr_file.close()
            except Exception:
                pass

    def _api_server(self) -> str:
        if self._api_socket:
            return f"unix://{self._api_socket}"
        return f"127.0.0.1:{self._api_port}"

    def _run_statsquery(self, pattern: str) -> list[dict]:
        try:
            result = subprocess.run(
                [
                    str(self.xray_exe), "api", "statsquery",
                    f"--server={self._api_server()}",
                    "-pattern", pattern,
                ],
                capture_output=True, text=True, timeout=4, check=False,
                cwd=str(self.geo_dir),
                env={**os.environ, "XRAY_LOCATION_ASSET": str(self.geo_dir.resolve())},
            )
        except Exception as e:
            logger.debug("statsquery %s: %s", pattern, e)
            return []
        try:
            data = json.loads(result.stdout or "{}")
        except ValueError:
            logger.debug("statsquery: не JSON: %r", (result.stdout or "")[:200])
            return []
        return list(data.get("stat") or [])

    def query_traffic(self) -> tuple[int, int]:
        """(uplink, downlink) в байтах по TUN-инбаунду.

        Ядро отдаёт счётчики только через gRPC-API, поэтому запускаем
        `xray api statsquery` — короткоживущий процесс на каждый запрос.
        """
        if not self._current_had_tun:
            return 0, 0
        up = down = 0
        for item in self._run_statsquery("inbound>>>obxod-tun-in>>>traffic"):
            name = str(item.get("name") or "")
            value = item.get("value")
            if not isinstance(value, int):
                continue
            if name.endswith(">>>uplink"):
                up = value
            elif name.endswith(">>>downlink"):
                down = value
        return up, down

    def query_stats(self, enabled: list[str] | None = None) -> dict[str, Any]:
        """Счётчики Xray по включённым категориям мониторинга.

        Возвращает словарь id категории → значение (байты/количество/строка).
        Запрашиваются только те счётчики, что включены пользователем.
        """
        ids = set(enabled or self._enabled_stats_ids())
        out: dict[str, Any] = {}
        if not ids:
            return out

        def _sum(pattern: str, suffix: str) -> int:
            total = 0
            for item in self._run_statsquery(pattern):
                name = str(item.get("name") or "")
                value = item.get("value")
                if isinstance(value, int) and name.endswith(suffix):
                    total += value
            return total

        if ids & {"state", "speed", "volume", "inbound_up", "inbound_down"}:
            up, down = self.query_traffic()
            out["inbound_up"] = up
            out["inbound_down"] = down
        if ids & {"proxy_up", "proxy_down"}:
            out["proxy_up"] = _sum("inbound>>>obxod-proxy-in>>>traffic", ">>>uplink")
            out["proxy_down"] = _sum("inbound>>>obxod-proxy-in>>>traffic", ">>>downlink")
        if ids & {"outbound_up", "outbound_down"}:
            out["outbound_up"] = _sum("outbound>>>", ">>>uplink")
            out["outbound_down"] = _sum("outbound>>>", ">>>downlink")
        if ids & {"user_up", "user_down"}:
            out["user_up"] = _sum("user>>>", ">>>uplink")
            out["user_down"] = _sum("user>>>", ">>>downlink")
        if "online_users" in ids:
            out["online_users"] = self._query_online_users()
        if "system" in ids:
            out["system"] = self._query_system_stats()
        return out

    def _query_online_users(self) -> int:
        try:
            result = subprocess.run(
                [
                    str(self.xray_exe), "api", "statsgetallonlineusers",
                    f"--server={self._api_server()}",
                ],
                capture_output=True, text=True, timeout=4, check=False,
                cwd=str(self.geo_dir),
                env={**os.environ, "XRAY_LOCATION_ASSET": str(self.geo_dir.resolve())},
            )
            data = json.loads(result.stdout or "{}")
        except Exception as e:
            logger.debug("online_users: %s", e)
            return 0
        users = data.get("users") or data.get("onlineUsers") or data.get("user") or []
        if isinstance(users, list):
            return len(users)
        return int(users or 0)

    def _query_system_stats(self) -> str:
        """Системная статистика Xray (Go runtime): потоки, память, GC, аптайм."""
        try:
            result = subprocess.run(
                [
                    str(self.xray_exe), "api", "statssys",
                    f"--server={self._api_server()}",
                ],
                capture_output=True, text=True, timeout=4, check=False,
                cwd=str(self.geo_dir),
                env={**os.environ, "XRAY_LOCATION_ASSET": str(self.geo_dir.resolve())},
            )
            data = json.loads(result.stdout or "{}")
        except Exception as e:
            logger.debug("system_stats: %s", e)
            return ""
        if not isinstance(data, dict) or not data:
            return ""
        try:
            import notification_design

            fmt_bytes = notification_design.format_bytes
        except Exception:
            fmt_bytes = lambda v: f"{int(v or 0)} B"  # noqa: E731
        parts: list[str] = []
        goroutines = data.get("NumGoroutine")
        if isinstance(goroutines, (int, float)):
            parts.append(f"Потоки {int(goroutines)}")
        mem = data.get("Sys")
        if isinstance(mem, (int, float)):
            parts.append(f"Память {fmt_bytes(mem)}")
        gc = data.get("NumGC")
        if isinstance(gc, (int, float)):
            parts.append(f"GC {int(gc)}")
        uptime = data.get("Uptime")
        if isinstance(uptime, (int, float)):
            parts.append(f"Аптайм {int(uptime)} с")
        return " · ".join(parts)

    def _cleanup_api_socket(self) -> None:
        """Удаляет залипший unix-сокет API перед стартом ядра.

        Go не переиспользует существующий файл сокета: после аварийного
        завершения ядра Xray падает с «address already in use».
        """
        if not self._api_socket:
            return
        for path in (self._api_socket, self._api_socket + ".lock"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.debug("Не удалось удалить %s: %s", path, e)

    def _remove_log_files(self) -> None:
        """Удаляет файлы логов ядра, когда логирование выключено."""
        for path in (self.log_file, self.logs_dir / "x-ray-stderr.log"):
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.debug("Не удалось удалить %s: %s", path, e)

    def _dump_runtime_config(self, runtime: dict) -> None:
        """Сохраняет редактированную копию runtime-конфига в logs/.

        Пароль прокси заменяется на `***`, чтобы не лежать в открытом виде.
        Дамп создаётся только при включённой настройке; при выключенной
        предыдущий файл удаляется.
        """
        dump_path = self.logs_dir / RUNTIME_CONFIG_DUMP
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            (self.logs_dir / RUNTIME_META_DUMP).write_text(
                json.dumps({
                    "inbound_ports": _extract_inbound_ports(runtime),
                    "had_tun": _has_tun(runtime),
                    "mode": self._current_mode,
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception as e:
            logger.debug("Не удалось сохранить runtime-мету: %s", e)
        if not bool(self.app.config.get("runtime_config_dump_enabled", False)):
            try:
                dump_path.unlink(missing_ok=True)
            except OSError as e:
                logger.debug("Не удалось удалить runtime-конфиг: %s", e)
            return
        try:
            redacted = copy.deepcopy(runtime)
            for inbound in redacted.get("inbounds") or []:
                settings = inbound.get("settings") or {}
                accounts = settings.get("accounts")
                if isinstance(accounts, list):
                    for account in accounts:
                        if isinstance(account, dict) and "password" in account:
                            account["password"] = "***"
                if isinstance(settings.get("password"), str):
                    settings["password"] = "***"
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            dump_path.write_text(
                json.dumps(redacted, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception as e:
            logger.debug("Не удалось сохранить runtime-конфиг: %s", e)

    def _post_start_on_loop(self) -> None:
        """Runs on the event loop thread."""
        self._start_cleaner()
        if self._ready_task and not self._ready_task.done():
            self._ready_task.cancel()
        try:
            self._ready_task = asyncio.create_task(self._await_ready())
        except RuntimeError:
            self._ready_task = None

    async def _await_ready(self, timeout: float = 20.0) -> None:
        from platform_info import is_mobile

        ports = list(self._current_inbound_ports)
        is_tun_mode = self._current_had_tun
        deadline = time.monotonic() + timeout

        try:
            if is_mobile():
                await self._await_ready_android(deadline, timeout)
                return

            while time.monotonic() < deadline:
                client = self._supervisor_client
                if client is not None:
                    try:
                        # client.status() — socket I/O, не блокируем loop.
                        resp = await asyncio.to_thread(client.status)
                        if resp.get("ok"):
                            xray = resp.get("xray") or {}
                            if not xray.get("running") and xray.get("exit_code") is not None:
                                rc = xray.get("exit_code")
                                logger.warning(
                                    "Xray умер при старте (exit=%s). Смотри %s",
                                    rc, self.log_file.name,
                                )
                                self._last_exit_code = int(rc)
                                self._current_inbound_ports = []
                                self._current_had_tun = False
                                self._runtime_config = {}
                                reason = describe_exit_code(rc)
                                self._set_status(
                                    STATUS_ERROR,
                                    f"Соединение не установлено: "
                                    f"{reason.status_message}",
                                )
                                return
                    except Exception as exc:
                        logger.debug("_await_ready: %s", exc)

                if ports:
                    if any(_port_open("127.0.0.1", p) for p in ports):
                        self._set_status(STATUS_RUNNING, "Xray работает")
                        return
                elif is_tun_mode and time.monotonic() > deadline - timeout + 2.0:
                    self._set_status(STATUS_RUNNING, "Xray работает (TUN)")
                    return

                await asyncio.sleep(0.4)

            self._set_status(STATUS_ERROR,
                             f"Xray не поднялся за {int(timeout)} сек")
        except asyncio.CancelledError:
            return

    async def _await_ready_android(self, deadline: float, timeout: float) -> None:
        """Android: ядро запущено напрямую, supervisor'а нет.

        Проверяем, что процесс жив, и (если есть прокси-инбаунды) что порт
        слушается. Пустой список портов — не ошибка: конфиг может не иметь
        локальных инбаундов.
        """
        ports = list(self._current_inbound_ports)
        try:
            while time.monotonic() < deadline:
                proc = getattr(self, "_android_proc", None)
                if proc is None:
                    self._set_status(STATUS_ERROR, "Ядро не запущено")
                    return
                rc = proc.poll()
                if rc is not None:
                    self._last_exit_code = int(rc)
                    self._current_inbound_ports = []
                    self._current_had_tun = False
                    self._runtime_config = {}
                    reason = describe_exit_code(rc)
                    logger.warning("Xray (Android) умер при старте (exit=%s)", rc)
                    android_vpn.release_tun()
                    self._set_status(
                        STATUS_ERROR,
                        f"Соединение не установлено: {reason.status_message}",
                    )
                    return

                if ports:
                    if any(_port_open("127.0.0.1", p) for p in ports):
                        # Порт мог открыть чужой процесс — убеждаемся,
                        # что наше ядро всё ещё живо.
                        await asyncio.sleep(0.3)
                        if proc.poll() is None:
                            self._set_status(STATUS_RUNNING, "Xray работает")
                            return
                else:
                    # Нет портов для проверки — даём ядру секунду на инициализацию.
                    if time.monotonic() > deadline - timeout + 1.0:
                        self._set_status(STATUS_RUNNING, "Xray работает")
                        return

                await asyncio.sleep(0.3)

            self._set_status(
                STATUS_ERROR, f"Xray не поднялся за {int(timeout)} сек"
            )
        except asyncio.CancelledError:
            return

    def stop(self) -> None:
        # Отмена asyncio-задач — через loop: метод могут вызвать
        # из рабочего потока (asyncio.to_thread).
        self._schedule_on_loop(self._cancel_loop_tasks)

        # Сразу показываем «Отключение...»: UI не должен ждать supervisor'а.
        self._set_status(STATUS_STOPPING, "Отключение...")

        from platform_info import is_mobile

        if is_mobile():
            self._android_stop_proc()
            self._current_inbound_ports = []
            self._current_had_tun = False
            self._runtime_config = {}
            self.active_pinger.reset()
            self._set_status(STATUS_STOPPED, "Отключено")
            return

        client = self._supervisor_client
        if client is not None:
            try:
                resp = client.stop()
                if not resp.get("ok"):
                    msg = resp.get("error") or resp.get("message") or "unknown error"
                    logger.warning("supervisor stop failed: %s", msg)
                    self._set_status(
                        STATUS_ERROR,
                        f"Не удалось остановить Xray: {msg}",
                    )
                    return
            except Exception as e:
                logger.warning("supervisor stop exception: %s", e)
                self._set_status(STATUS_ERROR, f"Не удалось остановить Xray: {e}")
                return

        self._current_inbound_ports = []
        self._current_had_tun = False
        self._runtime_config = {}
        self._last_exit_code = None
        self.active_pinger.reset()
        self._set_status(STATUS_STOPPED, "")

    def _cancel_loop_tasks(self) -> None:
        """Runs on the event loop thread."""
        for attr in ("_ready_task", "_cleaner_task"):
            task = getattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, attr, None)

    async def restart(self, xray_config: dict) -> None:
        # stop()/start() ходят в сокет supervisor'а — уводим в поток,
        # чтобы не подвешивать event loop.
        await asyncio.to_thread(self.stop)
        await asyncio.sleep(0.3)
        await asyncio.to_thread(self.start, xray_config)

    @property
    def is_running(self) -> bool:
        from platform_info import is_mobile

        if is_mobile():
            proc = getattr(self, "_android_proc", None)
            if proc is None:
                self._adopt_android_core()
                proc = getattr(self, "_android_proc", None)
            return proc is not None and proc.poll() is None
        self._refresh()
        client = self._supervisor_client
        if client is None:
            return False
        try:
            resp = client.status()
        except Exception:
            return False
        if not resp.get("ok"):
            return False
        return bool((resp.get("xray") or {}).get("running"))

    # ------------------------------------------------------------------
    # Ротация логов
    # ------------------------------------------------------------------
    def _clean_logs(self) -> None:
        if not bool(self.app.config.get("xray_log_enabled", False)):
            self._remove_log_files()
            return
        if not self.log_file.exists():
            return

        try:
            size = self.log_file.stat().st_size
        except OSError:
            return

        if size > MAX_LOG_SIZE_BYTES:
            try:
                with open(self.log_file, "rb") as f:
                    f.seek(max(0, size - KEEP_TAIL_BYTES))
                    tail = f.read()
                nl = tail.find(b"\n")
                if nl >= 0:
                    tail = tail[nl + 1:]
                with open(self.log_file, "wb") as f:
                    f.write(tail)
                logger.info(
                    "Лог усечён: %d → %d байт (size cap %d)",
                    size, len(tail), MAX_LOG_SIZE_BYTES,
                )
                return
            except OSError as e:
                logger.debug("Не удалось усечь большой лог: %s", e)
                return

        cutoff = datetime.now() - timedelta(
            minutes=int(self._config.get("log_rotate_minutes", 10))
        )
        try:
            with open(self.log_file, "r+", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
                kept = [
                    ln for ln in lines
                    if (ts := self._parse_timestamp(ln)) is None or ts >= cutoff
                ]
                if len(kept) != len(lines):
                    f.seek(0)
                    f.truncate()
                    f.writelines(kept)
                    f.flush()
        except PermissionError:
            logger.debug("Лог занят Xray, пропускаю цикл ротации")
        except OSError as e:
            logger.debug("Ошибка ротации логов: %s", e)

    @staticmethod
    def _parse_timestamp(line: str) -> datetime | None:
        m = re.match(r"(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})", line)
        if m:
            try:
                return datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S")
            except ValueError:
                pass
        return None

    async def _clean_loop(self) -> None:
        interval = max(20, int(self._config.get("log_rotate_minutes", 10)) * 60 // 10)
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await asyncio.to_thread(self._clean_logs)
                except Exception as e:
                    logger.error("Ошибка очистки логов: %s", e, exc_info=True)
        except asyncio.CancelledError:
            return

    def _start_cleaner(self) -> None:
        if self._cleaner_task is None or self._cleaner_task.done():
            try:
                loop = asyncio.get_running_loop()
                self._cleaner_task = loop.create_task(self._clean_loop())
            except RuntimeError:
                pass
