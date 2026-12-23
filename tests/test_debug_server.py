"""Тесты локального debug-сервера и выдачи доступов."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import debug_server


class _FakeApp:
    def __init__(self):
        self.grants = []
        self.pending = {}
        self.settings = {}
        self.dispatched = []
        self.logs = []

    def request_access(self, name, ttl):
        entry = {"id": "req1", "name": name, "ttl": ttl, "event": threading.Event(), "allow": False}
        self.pending["req1"] = entry
        entry["event"].wait(timeout=5)
        if not entry["allow"]:
            return {"ok": False, "error": "denied"}
        return {"ok": True, "token": "abc123", "name": name, "ttl_minutes": ttl}

    def validate_access(self, token, name):
        now = int(time.time())
        return any(
            g["token"] == token and g["name"] == name and g["expires_at"] > now
            for g in self.grants
        )

    def session_request(self, name):
        entry = {
            "id": "s1", "name": name, "code": "123456",
            "decision": threading.Event(), "code_event": threading.Event(),
            "allow": False,
        }
        self.pending["s1"] = entry
        entry["decision"].wait(timeout=5)
        if not entry["allow"]:
            return {"ok": False, "error": "denied"}
        return {"ok": True, "code": "123456", "name": name}

    def session_wait(self, name, code):
        entry = self.pending.get("s1")
        if entry is None or entry["code"] != code or entry["name"] != name:
            return {"ok": False, "error": "unknown session request"}
        if not entry["code_event"].wait(timeout=5):
            return {"ok": False, "error": "timeout"}
        return {"ok": True, "username": name, "token": "sess-token"}


def _start(app):
    handlers = debug_server.DebugHandlers(
        status=lambda: {"xray_status": "running"},
        stats=lambda: {"traffic": {"up": 1, "down": 2}},
        logs=lambda source, lines: {"source": source, "lines": ["a", "b"][-lines:]},
        eval_js=lambda js: "ok",
        dispatch=lambda msg: app.dispatched.append(msg),
        update_setting=lambda key, value: app.settings.setdefault(key, value) or {"ok": True},
        log=lambda message: app.logs.append(message),
        request_access=app.request_access,
        validate_access=app.validate_access,
        list_grants=lambda: app.grants,
        revoke_grant=lambda gid: False,
        session_request=app.session_request,
        session_wait=app.session_wait,
        files_list=lambda path: {"ok": True, "path": path, "entries": []},
        files_read=lambda path: {"ok": True, "path": path, "content": "{}"},
        files_write=lambda path, content: {"ok": True, "path": path},
        files_delete=lambda path: {"ok": True, "path": path, "deleted": True},
        routing_list=lambda: {"ok": True, "sets": [], "active": None},
        routing_activate=lambda name: {"ok": True, "active": name},
        routing_validate=lambda name, preset: {"ok": True, "errors": []},
        routing_decide=lambda domain: {"ok": True, "domain": domain},
        runtime_config=lambda: {"routing": {"rules": []}},
        geo_categories=lambda source, limit, needle: {
            "ok": True, "categories": [], "total": 0,
        },
        settings=lambda include_secrets: {"mode": "tun"},
        action=lambda action, body: {"ok": True, "action": action},
        probe=lambda url, via: {"ok": True, "via": via, "url": url},
        refresh_ui=lambda: {"ok": True},
        notification_list=lambda: {"ok": True, "designs": [], "active": "default"},
        notification_get=lambda name: {"ok": True, "name": name, "design": {}},
        notification_save=lambda name, design: {"ok": True, "name": name},
        notification_delete=lambda name: {"ok": True, "name": name, "deleted": True},
        notification_select=lambda name: {"ok": True, "active": name},
        notification_export=lambda name: {"ok": True, "name": name, "design": {}},
        notification_import=lambda design: {"ok": True, "name": design.get("name")},
        notification_preview=lambda design: {"ok": True, "preview": {}},
        notification_stats=lambda design: {"ok": True, "enabled": [], "values": {}},
        iface_import=lambda content, path: {"ok": True, "name": "imp"},
        iface_export=lambda kind, name, path: {"ok": True, "type": kind, "name": name},
    )
    server = debug_server.DebugServer(0, handlers)
    assert server.start()
    return server


def _call(port, method, path, payload=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_health_is_open_and_rest_requires_auth():
    app = _FakeApp()
    server = _start(app)
    try:
        port = server._httpd.server_address[1]
        code, body = _call(port, "GET", "/health")
        assert code == 200 and body["ok"] is True
        code, body = _call(port, "GET", "/status")
        assert code == 401
        code, body = _call(port, "POST", "/ui/eval", {"js": "1"})
        assert code == 401
    finally:
        server.stop()


def test_access_request_waits_for_decision_and_issues_token():
    app = _FakeApp()
    server = _start(app)
    try:
        port = server._httpd.server_address[1]
        result = {}

        def worker():
            result["resp"] = _call(
                port, "POST", "/access/request", {"name": "agent-x", "ttl_minutes": 15}
            )

        t = threading.Thread(target=worker)
        t.start()
        deadline = time.time() + 3
        while "req1" not in app.pending and time.time() < deadline:
            time.sleep(0.02)
        entry = app.pending["req1"]
        assert entry["name"] == "agent-x" and entry["ttl"] == 15
        app.grants.append({
            "id": "g1", "name": "agent-x", "token": "abc123",
            "created_at": int(time.time()), "expires_at": int(time.time()) + 900,
        })
        entry["allow"] = True
        entry["event"].set()
        t.join(timeout=5)
        code, body = result["resp"]
        assert code == 200 and body["ok"] is True
        assert body["token"] == "abc123"

        code, body = _call(
            port, "GET", "/status",
            headers={"Authorization": "Bearer abc123", "X-Agent-Name": "agent-x"},
        )
        assert code == 200 and body["status"]["xray_status"] == "running"
        code, _ = _call(
            port, "GET", "/status",
            headers={"Authorization": "Bearer abc123", "X-Agent-Name": "other"},
        )
        assert code == 401
    finally:
        server.stop()


def _auth_headers():
    return {"Authorization": "Bearer abc123", "X-Agent-Name": "agent-x"}


def _start_authorized(app):
    server = _start(app)
    app.grants.append({
        "id": "g1", "name": "agent-x", "token": "abc123",
        "created_at": int(time.time()), "expires_at": int(time.time()) + 900,
    })
    return server


def test_new_endpoints_require_auth():
    app = _FakeApp()
    server = _start(app)
    try:
        port = server._httpd.server_address[1]
        for method, path in (
            ("GET", "/files?path=routing"),
            ("GET", "/files/content?path=app-config.json"),
            ("GET", "/routing"),
            ("GET", "/routing/decide?domain=example.com"),
            ("GET", "/runtime-config"),
            ("GET", "/geo/categories?file=geosite"),
            ("GET", "/settings"),
            ("POST", "/files"),
            ("POST", "/files/delete"),
            ("POST", "/routing/activate"),
            ("POST", "/routing/validate"),
            ("POST", "/probe"),
            ("POST", "/ui/refresh"),
            ("GET", "/notification"),
            ("GET", "/notification/get?name=default"),
            ("GET", "/notification/export?name=default"),
            ("POST", "/notification/save"),
            ("POST", "/notification/delete"),
            ("POST", "/notification/select"),
            ("POST", "/notification/import"),
            ("POST", "/notification/preview"),
            ("POST", "/notification/stats"),
            ("POST", "/iface/import"),
            ("POST", "/iface/export"),
        ):
            code, _ = _call(port, method, path, {} if method == "POST" else None)
            assert code == 401, (method, path)
    finally:
        server.stop()


def test_files_and_routing_endpoints_roundtrip():
    app = _FakeApp()
    server = _start_authorized(app)
    try:
        port = server._httpd.server_address[1]
        code, body = _call(port, "GET", "/files?path=routing", headers=_auth_headers())
        assert code == 200 and body["ok"] is True

        code, body = _call(
            port, "POST", "/files",
            {"path": "routing/x.json", "content": "{}"}, headers=_auth_headers(),
        )
        assert code == 200 and body["path"] == "routing/x.json"

        code, body = _call(
            port, "POST", "/files/delete", {"path": "routing/x.json"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["deleted"] is True

        code, body = _call(port, "GET", "/routing", headers=_auth_headers())
        assert code == 200 and body["ok"] is True

        code, body = _call(
            port, "POST", "/routing/activate", {"name": "RU-gov-direct"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["active"] == "RU-gov-direct"

        code, body = _call(
            port, "POST", "/routing/validate", {"name": "RU-gov-direct"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["ok"] is True

        code, body = _call(
            port, "GET", "/routing/decide?domain=www.gosuslugi.ru",
            headers=_auth_headers(),
        )
        assert code == 200 and body["domain"] == "www.gosuslugi.ru"

        code, body = _call(
            port, "GET", "/geo/categories?file=geosite&q=gov",
            headers=_auth_headers(),
        )
        assert code == 200 and body["ok"] is True

        code, body = _call(port, "GET", "/settings", headers=_auth_headers())
        assert code == 200 and body["settings"]["mode"] == "tun"

        code, body = _call(
            port, "POST", "/probe", {"url": "https://example.com", "via": "direct"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["via"] == "direct"

        code, body = _call(
            port, "POST", "/action", {"action": "connect"}, headers=_auth_headers(),
        )
        assert code == 200 and body["action"] == "connect"

        code, body = _call(port, "POST", "/ui/refresh", {}, headers=_auth_headers())
        assert code == 200 and body["ok"] is True

        code, body = _call(port, "GET", "/notification", headers=_auth_headers())
        assert code == 200 and body["ok"] is True

        code, body = _call(
            port, "POST", "/notification/save",
            {"name": "my", "design": {"title": "{config}"}},
            headers=_auth_headers(),
        )
        assert code == 200 and body["name"] == "my"

        code, body = _call(
            port, "POST", "/notification/select", {"name": "my"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["active"] == "my"

        code, body = _call(
            port, "POST", "/notification/import",
            {"design": {"name": "imp", "title": "{config}"}},
            headers=_auth_headers(),
        )
        assert code == 200 and body["name"] == "imp"

        code, body = _call(
            port, "POST", "/notification/preview", {"design": {"title": "{config}"}},
            headers=_auth_headers(),
        )
        assert code == 200 and body["ok"] is True

        code, body = _call(
            port, "POST", "/iface/import",
            {"content": '{"type":"notification","name":"x"}'},
            headers=_auth_headers(),
        )
        assert code == 200 and body["name"] == "imp"

        code, body = _call(
            port, "POST", "/iface/export",
            {"type": "notification", "name": "default"},
            headers=_auth_headers(),
        )
        assert code == 200 and body["type"] == "notification"
    finally:
        server.stop()


def test_files_write_rejects_missing_content():
    app = _FakeApp()
    server = _start_authorized(app)
    try:
        port = server._httpd.server_address[1]
        code, body = _call(
            port, "POST", "/files", {"path": "routing/x.json"},
            headers=_auth_headers(),
        )
        assert code == 400 and body["ok"] is False
    finally:
        server.stop()


def test_session_request_and_wait_issue_long_lived_token():
    app = _FakeApp()
    server = _start(app)
    try:
        port = server._httpd.server_address[1]
        result = {}

        def worker():
            result["resp"] = _call(
                port, "POST", "/session/request", {"name": "agent-s"}
            )

        t = threading.Thread(target=worker)
        t.start()
        deadline = time.time() + 3
        while "s1" not in app.pending and time.time() < deadline:
            time.sleep(0.02)
        entry = app.pending["s1"]
        assert entry["name"] == "agent-s"
        entry["allow"] = True
        entry["decision"].set()
        t.join(timeout=5)
        code, body = result["resp"]
        assert code == 200 and body["ok"] is True
        assert body["code"] == "123456"

        entry["code_event"].set()
        code, body = _call(
            port, "GET", "/session/wait?name=agent-s&code=123456"
        )
        assert code == 200 and body["ok"] is True
        assert body["token"] == "sess-token"
        assert body["username"] == "agent-s"

        code, body = _call(
            port, "GET", "/session/wait?name=agent-s&code=000000"
        )
        assert code == 403 and body["ok"] is False
    finally:
        server.stop()


def test_session_endpoints_validate_input():
    app = _FakeApp()
    server = _start(app)
    try:
        port = server._httpd.server_address[1]
        code, body = _call(port, "POST", "/session/request", {})
        assert code == 400 and body["ok"] is False
        code, body = _call(port, "GET", "/session/wait?name=agent-s")
        assert code == 400 and body["ok"] is False
    finally:
        server.stop()


def test_handler_errors_map_to_status_codes():
    app = _FakeApp()
    server = _start_authorized(app)
    try:
        port = server._httpd.server_address[1]

        def boom(_path):
            raise ValueError("bad path")

        def missing(_path):
            raise FileNotFoundError("no file")

        server.handlers.files_read = boom
        code, body = _call(
            port, "GET", "/files/content?path=x", headers=_auth_headers()
        )
        assert code == 400 and body["error"] == "bad path"

        server.handlers.files_read = missing
        code, body = _call(
            port, "GET", "/files/content?path=x", headers=_auth_headers()
        )
        assert code == 404 and body["error"] == "no file"
    finally:
        server.stop()
