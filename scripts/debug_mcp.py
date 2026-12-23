"""MCP-сервер для отладки Obxod-BOX через локальный debug HTTP API.

Запуск (stdio):
    set OBXOD_DEBUG_URL=http://127.0.0.1:2831
    python scripts/debug_mcp.py

Аутентификация в стиле adb:
    1. Агент вызывает obxod_request_access(name, ttl_minutes).
    2. В приложении всплывает окно подтверждения с именем и сроком.
    3. После подтверждения агент получает короткий токен.
    4. Дальше все вызовы идут с этим токеном и тем же именем.

На Android перед подключением пробросьте порт:
    adb forward tcp:2831 tcp:2831
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from mcp.server.mcpserver import MCPServer

BASE_URL = os.environ.get("OBXOD_DEBUG_URL", "http://127.0.0.1:2831").rstrip("/")
AGENT_NAME = os.environ.get("OBXOD_AGENT_NAME", "mcp-agent")
TOKEN = os.environ.get("OBXOD_DEBUG_TOKEN", "")

server = MCPServer(
    name="obxod-debug",
    instructions=(
        "Отладка приложения Obxod-BOX: состояние VPN/Xray, логи, статистика, "
        "UI-состояние и управление интерфейсом через локальный debug-сервер. "
        "Сначала вызовите obxod_request_access — пользователь подтвердит доступ "
        "в приложении, и вы получите короткий токен."
    ),
)


def _request(
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: float = 15.0,
    auth: bool = True,
) -> Any:
    url = BASE_URL + path
    data = None
    headers = {"Accept": "application/json", "X-Agent-Name": AGENT_NAME}
    if auth and TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return {"ok": False, "http_status": e.code, "error": body}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": True, "raw": raw}


@server.tool()
def obxod_health() -> dict:
    """Проверить доступность debug-сервера приложения (без токена)."""
    return _request("GET", "/health", auth=False)


@server.tool()
def obxod_request_access(name: str = "", ttl_minutes: int = 30) -> dict:
    """Запросить доступ у пользователя.

    В приложении появится окно подтверждения с именем агента и сроком.
    После подтверждения вернётся короткий токен — сохраните его и передайте
    в obxod_use_token (или задайте OBXOD_DEBUG_TOKEN).
    """
    global AGENT_NAME, TOKEN
    agent = (name or AGENT_NAME or "mcp-agent").strip()
    if not agent:
        agent = "mcp-agent"
    result = _request(
        "POST",
        "/access/request",
        {"name": agent, "ttl_minutes": int(ttl_minutes)},
        timeout=130.0,
        auth=False,
    )
    if result.get("ok") and result.get("token"):
        AGENT_NAME = agent
        TOKEN = str(result["token"])
    return result


@server.tool()
def obxod_use_token(token: str, name: str = "") -> dict:
    """Установить ранее выданный токен и имя агента для текущей сессии."""
    global TOKEN, AGENT_NAME
    TOKEN = token.strip()
    if name.strip():
        AGENT_NAME = name.strip()
    return {"ok": True, "name": AGENT_NAME}


@server.tool()
def obxod_session_request(name: str = "") -> dict:
    """Запросить долговременную сессию (без срока действия).

    Пользователь подтвердит запрос в приложении и получит 6-значный код.
    Затем вызовите obxod_session_wait с этим кодом.
    """
    global AGENT_NAME
    agent = (name or AGENT_NAME or "mcp-agent").strip() or "mcp-agent"
    result = _request(
        "POST", "/session/request", {"name": agent}, timeout=130.0, auth=False
    )
    if result.get("ok"):
        AGENT_NAME = agent
    return result


@server.tool()
def obxod_session_wait(code: str, name: str = "") -> dict:
    """Дождаться ввода кода пользователем и получить username + token.

    Соединение держится открытым до ввода кода (до 5 минут).
    """
    global TOKEN, AGENT_NAME
    agent = (name or AGENT_NAME or "mcp-agent").strip() or "mcp-agent"
    query = urllib.parse.urlencode({"name": agent, "code": code.strip()})
    result = _request("GET", f"/session/wait?{query}", timeout=320.0, auth=False)
    if result.get("ok") and result.get("token"):
        TOKEN = str(result["token"])
        AGENT_NAME = str(result.get("username") or agent)
    return result


@server.tool()
def obxod_status() -> dict:
    """Полное состояние приложения: Xray, сеть, VPN, активный конфиг."""
    return _request("GET", "/status")


@server.tool()
def obxod_stats() -> dict:
    """Статистика: трафик (up/down), диагностика, сеть."""
    return _request("GET", "/stats")


@server.tool()
def obxod_logs(source: str = "app", lines: int = 200) -> dict:
    """Хвост логов. source: app | xray | supervisor."""
    return _request("GET", f"/logs?source={source}&lines={int(lines)}")


@server.tool()
def obxod_ui_state() -> dict:
    """Состояние UI: открыты ли настройки, активная вкладка, статус, модалки."""
    return _request("GET", "/ui/state")


@server.tool()
def obxod_ui_eval(js: str) -> dict:
    """Выполнить произвольный JS в WebView и вернуть результат."""
    return _request("POST", "/ui/eval", {"js": js})


@server.tool()
def obxod_ui_call(method: str, args: list | None = None) -> dict:
    """Вызвать метод window.obxodDebug.

    Методы: state, openSettings, closeSettings, openFullSettings,
    closeFullSettings, selectTab, highlight, clearHighlight, click, text, setInput.
    """
    return _request("POST", "/ui/call", {"method": method, "args": args or []})


@server.tool()
def obxod_highlight(selector: str, duration_ms: int = 1200) -> dict:
    """Подсветить элемент (CSS-селектор) — агент «тыкает пальцем»."""
    return _request(
        "POST",
        "/ui/call",
        {"method": "highlight", "args": [selector, int(duration_ms)]},
    )


@server.tool()
def obxod_click(selector: str) -> dict:
    """Подсветить и нажать элемент по CSS-селектору."""
    return _request("POST", "/ui/call", {"method": "click", "args": [selector]})


@server.tool()
def obxod_action(action: str, params: dict | None = None) -> dict:
    """Отправить web-действие в приложение (toggle_connection, ping_all, ...)."""
    payload = dict(params or {})
    payload["action"] = action
    return _request("POST", "/action", payload)


@server.tool()
def obxod_set_setting(key: str, value: Any) -> dict:
    """Изменить настройку приложения (как из UI)."""
    return _request("POST", "/settings", {"key": key, "value": value})


@server.tool()
def obxod_settings(include_secrets: bool = False) -> dict:
    """Прочитать все настройки приложения (секреты скрыты по умолчанию)."""
    flag = "1" if include_secrets else "0"
    return _request("GET", f"/settings?secrets={flag}")


@server.tool()
def obxod_files_list(path: str = "") -> dict:
    """Список файлов в каталоге конфигурации (path относительно config_dir)."""
    return _request("GET", f"/files?path={urllib.parse.quote(path)}")


@server.tool()
def obxod_file_read(path: str) -> dict:
    """Прочитать файл из каталога конфигурации."""
    return _request("GET", f"/files/content?path={urllib.parse.quote(path)}")


@server.tool()
def obxod_file_write(path: str, content: str) -> dict:
    """Записать файл в каталог конфигурации (JSON валидируется)."""
    return _request("POST", "/files", {"path": path, "content": content})


@server.tool()
def obxod_file_delete(path: str) -> dict:
    """Удалить файл из каталога конфигурации."""
    return _request("POST", "/files/delete", {"path": path})


@server.tool()
def obxod_routing_list() -> dict:
    """Пресеты маршрутизации: список, активный, валидность, число правил."""
    return _request("GET", "/routing")


@server.tool()
def obxod_routing_activate(name: str) -> dict:
    """Активировать пресет маршрутизации и перезапустить ядро."""
    return _request("POST", "/routing/activate", {"name": name}, timeout=90.0)


@server.tool()
def obxod_routing_validate(name: str = "", preset: dict | None = None) -> dict:
    """Проверить пресет (по имени или переданным объектом) без применения."""
    payload: dict = {}
    if name:
        payload["name"] = name
    if preset is not None:
        payload["preset"] = preset
    return _request("POST", "/routing/validate", payload)


@server.tool()
def obxod_routing_decide(domain: str) -> dict:
    """Какое правило и outbound выбрало бы ядро для домена (по runtime-конфигу)."""
    return _request("GET", f"/routing/decide?domain={urllib.parse.quote(domain)}")


@server.tool()
def obxod_runtime_config() -> dict:
    """Эффективный runtime-конфиг Xray (то, что реально загружено ядром)."""
    return _request("GET", "/runtime-config")


@server.tool()
def obxod_geo_categories(file: str = "geosite", q: str = "", limit: int = 200) -> dict:
    """Категории geo-файла; q — фильтр по подстроке имени."""
    return _request(
        "GET",
        f"/geo/categories?file={urllib.parse.quote(file)}"
        f"&q={urllib.parse.quote(q)}&limit={int(limit)}",
    )


@server.tool()
def obxod_connect(force_insecure: bool = False) -> dict:
    """Подключить (идемпотентно: если уже подключено — ничего не делает)."""
    return _request(
        "POST", "/action",
        {"action": "connect", "force_insecure": bool(force_insecure)},
        timeout=120.0,
    )


@server.tool()
def obxod_disconnect() -> dict:
    """Отключить (идемпотентно)."""
    return _request("POST", "/action", {"action": "disconnect"}, timeout=120.0)


@server.tool()
def obxod_restart_core() -> dict:
    """Перезапустить ядро с текущим конфигом."""
    return _request("POST", "/action", {"action": "restart_core"}, timeout=120.0)


@server.tool()
def obxod_update_geofiles() -> dict:
    """Обновить geoip.dat/geosite.dat (ядро останавливается)."""
    return _request("POST", "/action", {"action": "update_geofiles"}, timeout=240.0)


@server.tool()
def obxod_probe(url: str, via: str = "tun") -> dict:
    """HTTP-запрос с устройства: via=tun (через туннель) или direct."""
    return _request("POST", "/probe", {"url": url, "via": via}, timeout=40.0)


@server.tool()
def obxod_refresh_ui() -> dict:
    """Перетолкнуть настройки и список пресетов в UI после внешних правок."""
    return _request("POST", "/ui/refresh", {}, timeout=40.0)


@server.tool()
def obxod_notification_list() -> dict:
    """Дизайны уведомления VPN: список, активный, доступные иконки."""
    return _request("GET", "/notification")


@server.tool()
def obxod_notification_get(name: str) -> dict:
    """Получить дизайн уведомления по имени вместе с превью."""
    return _request("GET", f"/notification/get?name={urllib.parse.quote(name)}")


@server.tool()
def obxod_notification_save(name: str, design: dict) -> dict:
    """Сохранить дизайн уведомления и сделать его активным."""
    return _request("POST", "/notification/save", {"name": name, "design": design})


@server.tool()
def obxod_notification_delete(name: str) -> dict:
    """Удалить дизайн уведомления (базовый default удалить нельзя)."""
    return _request("POST", "/notification/delete", {"name": name})


@server.tool()
def obxod_notification_select(name: str) -> dict:
    """Выбрать активный дизайн уведомления."""
    return _request("POST", "/notification/select", {"name": name})


@server.tool()
def obxod_notification_export(name: str) -> dict:
    """Экспортировать дизайн уведомления (JSON-объект)."""
    return _request("GET", f"/notification/export?name={urllib.parse.quote(name)}")


@server.tool()
def obxod_notification_import(design: dict) -> dict:
    """Импортировать дизайн уведомления (объект с полем name)."""
    return _request("POST", "/notification/import", {"design": design})


@server.tool()
def obxod_notification_preview(design: dict | None = None) -> dict:
    """Превью уведомления для переданного дизайна (или базового)."""
    payload: dict = {}
    if design is not None:
        payload["design"] = design
    return _request("POST", "/notification/preview", payload)


@server.tool()
def obxod_notification_stats(design: dict | None = None) -> dict:
    """Значения включённых в дизайне статов Xray (для отладки мониторинга)."""
    payload: dict = {}
    if design is not None:
        payload["design"] = design
    return _request("POST", "/notification/stats", payload)


@server.tool()
def obxod_iface_import(content: str = "", path: str = "") -> dict:
    """Импортировать конфиг интерфейса (JSON-строка или путь к файлу)."""
    payload: dict = {}
    if content:
        payload["content"] = content
    if path:
        payload["path"] = path
    return _request("POST", "/iface/import", payload)


@server.tool()
def obxod_iface_export(type: str, name: str, path: str = "") -> dict:
    """Экспортировать конфиг интерфейса (type=notification, name дизайна).

    Если path не задан — вернёт содержимое файла в ответе.
    """
    payload: dict = {"type": type, "name": name}
    if path:
        payload["path"] = path
    return _request("POST", "/iface/export", payload)


@server.tool()
def obxod_grants() -> dict:
    """Список выданных доступов."""
    return _request("GET", "/access/list")


@server.tool()
def obxod_revoke(grant_id: str) -> dict:
    """Отозвать доступ по id."""
    return _request("POST", "/access/revoke", {"id": grant_id})


@server.tool()
def obxod_log(message: str) -> dict:
    """Записать маркер в лог приложения (удобно для трассировки сценария)."""
    return _request("POST", "/log", {"message": message})


if __name__ == "__main__":
    server.run("stdio")
