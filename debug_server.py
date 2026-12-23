"""Локальный HTTP-сервер отладки для MCP-агента.

Слушает только 127.0.0.1. Аутентификация в стиле adb: агент сначала
запрашивает доступ (POST /access/request) — в приложении всплывает окно
подтверждения с именем агента и сроком; после подтверждения агент получает
короткий токен и дальше обращается к остальным эндпоинтам с этим токеном
и тем же именем.

На Android порт пробрасывается через `adb forward tcp:2831 tcp:2831`.

Эндпоинты (все, кроме /health и /access/request, требуют токен):

    GET  /health                     — живость сервера
    GET  /status                     — Xray, сеть, VPN, активный конфиг
    GET  /stats                      — трафик и диагностика
    GET  /logs?source=&lines=        — хвост логов (app|xray|supervisor)
    GET  /settings?secrets=0|1       — все настройки (секреты скрыты)
    GET  /files?path=                — список файлов config_dir
    GET  /files/content?path=        — содержимое файла config_dir
    GET  /routing                    — пресеты, активный, валидность
    GET  /routing/decide?domain=     — какое правило поймает домен
    GET  /runtime-config             — эффективный конфиг ядра
    GET  /geo/categories?file=&q=    — категории geosite.dat
    GET  /ui/state                   — состояние UI
    GET  /notification                — дизайны уведомления, активный, иконки
    GET  /notification/get?name=      — дизайн + превью
    GET  /notification/export?name=   — экспорт дизайна
    GET  /access/list                — выданные доступы

    POST /files                      — записать файл (JSON валидируется)
    POST /files/delete               — удалить файл
    POST /routing/activate           — активировать пресет (+рестарт ядра)
    POST /routing/validate           — проверить пресет без применения
    POST /action                     — connect|disconnect|restart_core|...
    POST /probe                      — HTTP-запрос с устройства (tun|direct)
    POST /ui/refresh                 — перетолкнуть настройки и пресеты в UI
    POST /ui/eval, /ui/call          — JS в WebView
    POST /notification/save          — сохранить дизайн уведомления
    POST /notification/delete        — удалить дизайн
    POST /notification/select        — выбрать активный дизайн
    POST /notification/import        — импортировать дизайн
    POST /notification/preview       — превью дизайна
    POST /notification/stats         — значения включённых статов Xray
    POST /iface/import               — импорт конфига интерфейса (content|path)
    POST /iface/export               — экспорт конфига интерфейса (type,name,path?)
    POST /settings                   — изменить одну настройку
    POST /log                        — маркер в лог приложения
    POST /access/request, /access/revoke
    POST /session/request           — запрос долговременной сессии (без токена)
    GET  /session/wait?name=&code=  — long-poll до ввода кода пользователем

Пути в /files всегда относительны config_dir; выход за его пределы — 400.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
DEFAULT_PORT = 2831


@dataclass
class DebugHandlers:
    status: Callable[[], dict]
    stats: Callable[[], dict]
    logs: Callable[[str, int], dict]
    eval_js: Callable[[str], Any]
    dispatch: Callable[[dict], None]
    update_setting: Callable[[str, Any], dict]
    log: Callable[[str], None]
    request_access: Callable[[str, int], dict]
    validate_access: Callable[[str, str], bool]
    list_grants: Callable[[], list[dict]]
    revoke_grant: Callable[[str], bool]
    # ── долговременные сессии ──
    session_request: Callable[[str], dict]
    session_wait: Callable[[str, str], dict]
    # ── файлы конфигурации ──
    files_list: Callable[[str], dict]
    files_read: Callable[[str], dict]
    files_write: Callable[[str, str], dict]
    files_delete: Callable[[str], dict]
    # ── маршрутизация ──
    routing_list: Callable[[], dict]
    routing_activate: Callable[[str], dict]
    routing_validate: Callable[[str | None, dict | None], dict]
    routing_decide: Callable[[str], dict]
    runtime_config: Callable[[], dict]
    geo_categories: Callable[[str, int, str], dict]
    # ── настройки, действия, диагностика ──
    settings: Callable[[bool], dict]
    action: Callable[[str, dict], dict]
    probe: Callable[[str, str], dict]
    refresh_ui: Callable[[], dict]
    # ── дизайны уведомления ──
    notification_list: Callable[[], dict]
    notification_get: Callable[[str], dict]
    notification_save: Callable[[str, dict], dict]
    notification_delete: Callable[[str], dict]
    notification_select: Callable[[str], dict]
    notification_export: Callable[[str], dict]
    notification_import: Callable[[dict], dict]
    notification_preview: Callable[[dict | None], dict]
    notification_stats: Callable[[dict | None], dict]
    # ── импорт/экспорт конфигов интерфейса ──
    iface_import: Callable[[str | None, str | None], dict]
    iface_export: Callable[[str, str, str | None], dict]


class _Handler(BaseHTTPRequestHandler):
    server_version = "ObxodDebug/1.0"

    def log_message(self, fmt, *args):
        logger.debug("debug http: " + fmt, *args)

    @property
    def owner(self) -> "DebugServer":
        return self.server.owner  # type: ignore[attr-defined]

    def _send(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _send_error(self, exc: Exception) -> None:
        """Ошибки валидации — 400, отсутствие файла — 404, остальное — 500."""
        if isinstance(exc, (ValueError, KeyError)):
            code = 400
        elif isinstance(exc, FileNotFoundError):
            code = 404
        else:
            code = 500
        self._send(code, {"ok": False, "error": str(exc)})

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"invalid json: {e}")
        if not isinstance(data, dict):
            raise ValueError("json object expected")
        return data

    def _token(self, query: dict) -> str:
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        token = self.headers.get("X-Debug-Token") or ""
        if token:
            return token.strip()
        return (query.get("token") or [""])[0].strip()

    def _agent_name(self, query: dict, body: dict | None = None) -> str:
        name = self.headers.get("X-Agent-Name") or ""
        if not name:
            name = (query.get("name") or [""])[0]
        if not name and body:
            name = str(body.get("name") or "")
        return name.strip()

    def _authorized(self, query: dict, body: dict | None = None) -> bool:
        token = self._token(query)
        name = self._agent_name(query, body)
        if not token or not name:
            return False
        try:
            return bool(self.owner.handlers.validate_access(token, name))
        except Exception as e:
            logger.debug("validate_access: %s", e)
            return False

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        h = self.owner.handlers
        if parsed.path == "/health":
            self._send(200, {"ok": True, "app": "obxod-box", "port": self.owner.port})
            return
        if parsed.path == "/session/wait":
            name = self._agent_name(query)
            code = (query.get("code") or [""])[0].strip()
            if not name or not code:
                self._send(400, {"ok": False, "error": "name and code required"})
                return
            try:
                result = h.session_wait(name, code)
            except Exception as e:
                logger.warning("session_wait: %s", e)
                self._send(500, {"ok": False, "error": str(e)})
                return
            self._send(200 if result.get("ok") else 403, result)
            return
        if not self._authorized(query):
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            if parsed.path == "/status":
                self._send(200, {"ok": True, "status": h.status()})
            elif parsed.path == "/stats":
                self._send(200, {"ok": True, "stats": h.stats()})
            elif parsed.path == "/logs":
                source = (query.get("source") or ["app"])[0]
                try:
                    lines = int((query.get("lines") or ["200"])[0])
                except ValueError:
                    lines = 200
                self._send(200, {"ok": True, "logs": h.logs(source, lines)})
            elif parsed.path == "/ui/state":
                js = (
                    "(function(){try{return JSON.stringify("
                    "window.obxodDebug && window.obxodDebug.state ? "
                    "window.obxodDebug.state() : null);}"
                    "catch(e){return JSON.stringify({error:String(e)});}})()"
                )
                raw = h.eval_js(js)
                state = raw
                if isinstance(raw, str):
                    try:
                        state = json.loads(raw)
                    except json.JSONDecodeError:
                        state = {"raw": raw}
                self._send(200, {"ok": True, "ui": state})
            elif parsed.path == "/access/list":
                self._send(200, {"ok": True, "grants": h.list_grants()})
            elif parsed.path == "/files":
                path = (query.get("path") or [""])[0]
                self._send(200, h.files_list(path))
            elif parsed.path == "/files/content":
                path = (query.get("path") or [""])[0]
                self._send(200, h.files_read(path))
            elif parsed.path == "/routing":
                self._send(200, h.routing_list())
            elif parsed.path == "/routing/decide":
                domain = (query.get("domain") or [""])[0]
                self._send(200, h.routing_decide(domain))
            elif parsed.path == "/runtime-config":
                self._send(200, {"ok": True, "config": h.runtime_config()})
            elif parsed.path == "/geo/categories":
                source = (query.get("file") or ["geosite"])[0]
                needle = (query.get("q") or [""])[0]
                try:
                    limit = int((query.get("limit") or ["200"])[0])
                except ValueError:
                    limit = 200
                self._send(200, h.geo_categories(source, limit, needle))
            elif parsed.path == "/settings":
                include_secrets = (query.get("secrets") or ["0"])[0] in (
                    "1", "true", "yes",
                )
                self._send(200, {"ok": True, "settings": h.settings(include_secrets)})
            elif parsed.path == "/notification":
                self._send(200, h.notification_list())
            elif parsed.path == "/notification/get":
                name = (query.get("name") or [""])[0]
                self._send(200, h.notification_get(name))
            elif parsed.path == "/notification/export":
                name = (query.get("name") or [""])[0]
                self._send(200, h.notification_export(name))
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except Exception as e:
            logger.warning("debug GET %s: %s", parsed.path, e)
            self._send_error(e)

    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        h = self.owner.handlers
        try:
            body = self._read_json()
        except ValueError as e:
            self._send(400, {"ok": False, "error": str(e)})
            return

        if parsed.path == "/access/request":
            name = self._agent_name(query, body)
            if not name:
                self._send(400, {"ok": False, "error": "name required"})
                return
            try:
                ttl = int(body.get("ttl_minutes") or 30)
            except (TypeError, ValueError):
                ttl = 30
            ttl = max(1, min(24 * 60, ttl))
            try:
                result = h.request_access(name, ttl)
            except Exception as e:
                logger.warning("request_access: %s", e)
                self._send(500, {"ok": False, "error": str(e)})
                return
            if result.get("ok"):
                self._send(200, result)
            else:
                self._send(403, result)
            return

        if parsed.path == "/session/request":
            name = self._agent_name(query, body)
            if not name:
                self._send(400, {"ok": False, "error": "name required"})
                return
            try:
                result = h.session_request(name)
            except Exception as e:
                logger.warning("session_request: %s", e)
                self._send(500, {"ok": False, "error": str(e)})
                return
            self._send(200 if result.get("ok") else 403, result)
            return

        if not self._authorized(query, body):
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            if parsed.path == "/ui/eval":
                js = str(body.get("js") or "")
                if not js:
                    self._send(400, {"ok": False, "error": "js required"})
                    return
                self._send(200, {"ok": True, "result": h.eval_js(js)})
            elif parsed.path == "/ui/call":
                method = str(body.get("method") or "")
                args = body.get("args") or []
                if not method or not isinstance(args, list):
                    self._send(400, {"ok": False, "error": "method and args required"})
                    return
                js = (
                    "(function(){try{var d=window.obxodDebug;"
                    "if(!d||typeof d[" + json.dumps(method) + "]!=='function')"
                    "return JSON.stringify({error:'unknown method'});"
                    "var r=d[" + json.dumps(method) + "].apply(d,"
                    + json.dumps(args, ensure_ascii=False) + ");"
                    "return JSON.stringify({ok:true,result:r});}"
                    "catch(e){return JSON.stringify({error:String(e)});}})()"
                )
                raw = h.eval_js(js)
                result = raw
                if isinstance(raw, str):
                    try:
                        result = json.loads(raw)
                    except json.JSONDecodeError:
                        result = {"raw": raw}
                self._send(200, {"ok": True, "result": result})
            elif parsed.path == "/settings":
                key = str(body.get("key") or "")
                if not key:
                    self._send(400, {"ok": False, "error": "key required"})
                    return
                result = h.update_setting(key, body.get("value"))
                self._send(200, result if isinstance(result, dict) else {"ok": True})
            elif parsed.path == "/files":
                path = str(body.get("path") or "")
                content = body.get("content")
                if not isinstance(content, str):
                    self._send(400, {"ok": False, "error": "content required"})
                    return
                self._send(200, h.files_write(path, content))
            elif parsed.path == "/files/delete":
                path = str(body.get("path") or "")
                self._send(200, h.files_delete(path))
            elif parsed.path == "/routing/activate":
                name = str(body.get("name") or "")
                if not name:
                    self._send(400, {"ok": False, "error": "name required"})
                    return
                self._send(200, h.routing_activate(name))
            elif parsed.path == "/routing/validate":
                name = body.get("name")
                preset = body.get("preset")
                if preset is not None and not isinstance(preset, dict):
                    self._send(400, {"ok": False, "error": "preset must be object"})
                    return
                self._send(200, h.routing_validate(
                    str(name) if name else None, preset
                ))
            elif parsed.path == "/action":
                action = str(body.get("action") or "")
                if not action:
                    self._send(400, {"ok": False, "error": "action required"})
                    return
                result = h.action(action, body)
                self._send(200, result if isinstance(result, dict) else {"ok": True})
            elif parsed.path == "/probe":
                url = str(body.get("url") or "")
                if not url:
                    self._send(400, {"ok": False, "error": "url required"})
                    return
                via = str(body.get("via") or "tun")
                self._send(200, h.probe(url, via))
            elif parsed.path == "/ui/refresh":
                self._send(200, h.refresh_ui())
            elif parsed.path == "/notification/save":
                name = str(body.get("name") or "")
                design = body.get("design")
                if not name or not isinstance(design, dict):
                    self._send(400, {"ok": False, "error": "name and design required"})
                    return
                self._send(200, h.notification_save(name, design))
            elif parsed.path == "/notification/delete":
                name = str(body.get("name") or "")
                if not name:
                    self._send(400, {"ok": False, "error": "name required"})
                    return
                self._send(200, h.notification_delete(name))
            elif parsed.path == "/notification/select":
                name = str(body.get("name") or "")
                if not name:
                    self._send(400, {"ok": False, "error": "name required"})
                    return
                self._send(200, h.notification_select(name))
            elif parsed.path == "/notification/import":
                design = body.get("design")
                if not isinstance(design, dict):
                    self._send(400, {"ok": False, "error": "design object required"})
                    return
                self._send(200, h.notification_import(design))
            elif parsed.path == "/notification/preview":
                design = body.get("design")
                if design is not None and not isinstance(design, dict):
                    self._send(400, {"ok": False, "error": "design must be object"})
                    return
                self._send(200, h.notification_preview(design))
            elif parsed.path == "/notification/stats":
                design = body.get("design")
                if design is not None and not isinstance(design, dict):
                    self._send(400, {"ok": False, "error": "design must be object"})
                    return
                self._send(200, h.notification_stats(design))
            elif parsed.path == "/iface/import":
                content = body.get("content")
                path = body.get("path")
                if content is not None and not isinstance(content, str):
                    self._send(400, {"ok": False, "error": "content must be string"})
                    return
                if content is None and not path:
                    self._send(400, {"ok": False, "error": "content or path required"})
                    return
                self._send(200, h.iface_import(content, str(path) if path else None))
            elif parsed.path == "/iface/export":
                kind = str(body.get("type") or "")
                name = str(body.get("name") or "")
                if not kind or not name:
                    self._send(400, {"ok": False, "error": "type and name required"})
                    return
                path = body.get("path")
                self._send(200, h.iface_export(
                    kind, name, str(path) if path else None
                ))
            elif parsed.path == "/log":
                message = str(body.get("message") or "")
                if message:
                    h.log(message)
                self._send(200, {"ok": True})
            elif parsed.path == "/access/revoke":
                grant_id = str(body.get("id") or "")
                if not grant_id:
                    self._send(400, {"ok": False, "error": "id required"})
                    return
                ok = h.revoke_grant(grant_id)
                self._send(200, {"ok": bool(ok)})
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except Exception as e:
            logger.warning("debug POST %s: %s", parsed.path, e)
            self._send_error(e)


class DebugServer:
    def __init__(
        self,
        port: int,
        handlers: DebugHandlers,
        host: str = "127.0.0.1",
    ) -> None:
        self.host = host
        self.port = int(port)
        self.handlers = handlers
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return (
            self._httpd is not None
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(self) -> bool:
        if self.running:
            return True
        try:
            httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
            httpd.daemon_threads = True
            httpd.owner = self  # type: ignore[attr-defined]
        except OSError as e:
            logger.warning("DebugServer bind %s:%d: %s", self.host, self.port, e)
            return False
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="debug-http", daemon=True
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception as e:
                logger.debug("DebugServer stop: %s", e)
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
