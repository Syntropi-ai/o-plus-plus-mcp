"""A local fake of the O++ MCP endpoint and its authorization server, for transport and auth tests."""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional


def fake_jwt(exp: float, sub: str = "agent") -> str:
    def seg(obj: Dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg({'sub': sub, 'exp': int(exp)})}.sig"


class FakeOpp:
    """State and scripted behaviour. Tests set ``tools[name] = handler(args, call_index) -> response``."""

    def __init__(self) -> None:
        self.valid_tokens = {"good-token"}
        self.tools: Dict[str, Callable[[Dict[str, Any], int], Any]] = {}
        self.calls: List[Dict[str, Any]] = []  # every tools/call: name, arguments, auth
        self.token_requests: List[Dict[str, str]] = []
        self.identity_requests: List[Dict[str, Any]] = []
        self.revoke_requests: List[Dict[str, Any]] = []
        self.device_script: List[Dict[str, Any]] = []  # responses to device_code polls, in order
        self.http_script: List[Any] = []  # (status, headers, body) answers that preempt /mcp handling
        self.sessions: set = set()
        self.session_required = True
        self.sse = False
        self.initialize_count = 0
        self.refresh_counter = 0
        self.assertion_ttl = 3600
        self.refresh_delay = 0.0  # seconds a refresh_token grant takes
        self.on_refresh: Optional[Callable[[Dict[str, str]], None]] = None  # runs before a refresh answers
        self.issuer_override: Optional[str] = None  # authorization server named by the resource metadata
        self.tools_list_loop = False  # tools/list keeps returning the same nextCursor
        self.claims_disabled = False  # the provider answers a claim start with auth_method_disabled
        self.lock = threading.Lock()

    # tool helpers
    @staticmethod
    def ok(structured: Dict[str, Any]) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(structured)}], "structuredContent": structured}

    @staticmethod
    def tool_error(code: str, message: str = "refused", **extra: Any) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps({"error": {"code": code, "message": message, **extra}})}],
                "isError": True}


class _Handler(BaseHTTPRequestHandler):
    server_version = "fake-opp"
    state: FakeOpp
    base: str

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name  # keep test output quiet
        pass

    def _send(self, status: int, body: Any = None, headers: Optional[Dict[str, str]] = None,
              content_type: str = "application/json") -> None:
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        if raw:
            self.send_header("Content-Type", content_type)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self) -> None:
        if self.path == "/.well-known/oauth-protected-resource/mcp":
            return self._send(200, {"resource": f"{self.base}/mcp",
                                    "authorization_servers": [self.state.issuer_override or self.base]})
        if self.path == "/.well-known/oauth-authorization-server":
            b = self.base
            return self._send(200, {
                "issuer": b, "token_endpoint": f"{b}/oauth2/token", "registration_endpoint": f"{b}/oauth2/register",
                "device_authorization_endpoint": f"{b}/oauth2/device_authorization",
                "revocation_endpoint": f"{b}/oauth2/revoke",
                "agent_auth": {"identity_endpoint": f"{b}/agent/identity", "claim_endpoint": f"{b}/agent/identity/claim",
                               "revocation_endpoint": f"{b}/oauth2/revoke", "identity_types_supported": ["anonymous"]},
            })
        self._send(404, {"error": {"code": "not_found", "message": "no"}})

    def do_DELETE(self) -> None:
        self.state.sessions.discard(self.headers.get("Mcp-Session-Id"))
        self._send(200)

    def do_POST(self) -> None:
        s = self.state
        raw = self._body()
        if self.path == "/oauth2/register":
            return self._send(201, {"client_id": "client-1"})
        if self.path == "/oauth2/device_authorization":
            return self._send(200, {"device_code": "secret-device-code", "user_code": "ABCD-EFGH",
                                    "verification_uri": f"{self.base}/device", "interval": 1, "expires_in": 600})
        if self.path == "/oauth2/revoke":
            s.revoke_requests.append({k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()})
            return self._send(200, {})
        if self.path == "/oauth2/token":
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
            s.token_requests.append(form)
            grant = form.get("grant_type") or ""
            if grant.endswith("device_code"):
                step = s.device_script.pop(0)
                if "status" in step:
                    return self._send(step["status"], step.get("body", b""), step.get("headers"))
                if "error" in step:
                    return self._send(400, step)
                s.valid_tokens.add(step["access_token"])
                return self._send(200, {"token_type": "Bearer", "expires_in": 300, **step})
            if grant == "refresh_token":
                time.sleep(s.refresh_delay)
                if s.on_refresh:
                    s.on_refresh(form)
                with s.lock:  # only the current refresh token works; each use rotates it
                    if form.get("refresh_token") != f"refresh-{s.refresh_counter}":
                        return self._send(400, {"error": "invalid_grant", "error_description": "stale refresh token"})
                    s.refresh_counter += 1
                    n = s.refresh_counter
                s.valid_tokens.add(f"access-{n}")
                return self._send(200, {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}",
                                        "token_type": "Bearer", "expires_in": 300})
            if grant.endswith("jwt-bearer"):
                token = f"agent-access-{len(s.token_requests)}"
                s.valid_tokens.add(token)
                return self._send(200, {"access_token": token, "token_type": "Bearer", "expires_in": 300})
            return self._send(400, {"error": "unsupported_grant_type"})
        if self.path == "/agent/identity/claim":
            body = json.loads(raw)
            s.identity_requests.append(body)
            if not body.get("login_hint"):  # WorkOS's service_auth claim requires it
                return self._send(400, {"code": "invalid_request",
                                        "message": "Invalid agent identity claim request body."})
            if body.get("claim_token") != "claim-secret":
                return self._send(400, {"code": "invalid_claim_token", "message": "bad claim token"})
            if s.claims_disabled:
                return self._send(400, {"code": "auth_method_disabled", "message": "Auth method is disabled."})
            return self._send(200, {"attempt": {"verification_uri": f"{self.base}/claim/abc"}})
        if self.path == "/agent/identity/claim/complete":
            body = json.loads(raw)
            s.identity_requests.append(body)
            if body.get("user_code") != "RIGHT-CODE":
                return self._send(400, {"code": "invalid_user_code", "message": "Wrong code."})
            return self._send(200, {"id": "reg_1", "identity": {
                "assertion": fake_jwt(time.time() + s.assertion_ttl, "claimed"),
                "refresh_token": {"value": "agent-refresh-0"}}})
        if self.path == "/agent/identity":
            body = json.loads(raw)
            s.identity_requests.append(body)
            n = len(s.identity_requests)
            identity: Dict[str, Any] = {"assertion": fake_jwt(time.time() + s.assertion_ttl, f"reg-{n}")}
            if body["type"] == "refresh":
                identity["refresh_token"] = {"value": f"agent-refresh-{n}"}
            return self._send(200, {"id": "reg_1", "identity": identity, "claim": {"token": "claim-secret"},
                                    "scopes": {"pre_claim": ["community:propose"], "post_claim": []}})
        if self.path == "/mcp":
            return self._mcp(raw)
        self._send(404)

    def _mcp(self, raw: bytes) -> None:
        s = self.state
        if s.http_script:
            status, headers, body = s.http_script.pop(0)
            return self._send(status, body, headers)
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else None
        if token is not None and token not in s.valid_tokens:
            return self._send(401, {"error": {"code": "unauthorized", "message": "Sign in."}},
                              {"WWW-Authenticate": f'Bearer error="unauthorized", resource_metadata="{self.base}/.well-known/oauth-protected-resource/mcp"'})
        msg = json.loads(raw)
        method = msg.get("method")
        if method == "initialize":
            s.initialize_count += 1
            sid = f"session-{s.initialize_count}"
            s.sessions.add(sid)
            return self._reply(msg["id"], {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                           "serverInfo": {"name": "fake-opp", "version": "1"},
                                           "instructions": "Use knowledge_search first."}, {"Mcp-Session-Id": sid})
        if s.session_required and self.headers.get("Mcp-Session-Id") not in s.sessions:
            return self._send(404, {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Session not found"}})
        if method == "notifications/initialized":
            return self._send(202)
        if method == "tools/list":
            cursor = (msg.get("params") or {}).get("cursor")
            if s.tools_list_loop:
                return self._reply(msg["id"], {"tools": [{"name": "x"}], "nextCursor": "again"})
            if cursor is None:
                return self._reply(msg["id"], {"tools": [{"name": "a"}], "nextCursor": "p2"})
            return self._reply(msg["id"], {"tools": [{"name": "b"}]})
        if method == "tools/call":
            params = msg["params"]
            with s.lock:
                index = sum(1 for c in s.calls if c["name"] == params["name"])
                s.calls.append({"name": params["name"], "arguments": params.get("arguments"), "token": token})
            handler = s.tools.get(params["name"])
            if handler is None:
                return self._reply(msg["id"], None, error={"code": -32602, "message": f"Unknown tool {params['name']}"})
            out = handler(params.get("arguments") or {}, index)
            if isinstance(out, tuple):  # (status, headers, body) raw HTTP answer
                return self._send(*[out[0], out[2], out[1]])
            return self._reply(msg["id"], out)
        self._reply(msg.get("id"), None, error={"code": -32601, "message": "Method not found"})

    def _reply(self, request_id: Any, result: Any, headers: Optional[Dict[str, str]] = None,
               error: Optional[Dict[str, Any]] = None) -> None:
        message = {"jsonrpc": "2.0", "id": request_id, **({"error": error} if error else {"result": result})}
        if self.state.sse:
            body = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {}})}\n\n" \
                   f"event: message\ndata: {json.dumps(message)}\n\n"
            return self._send(200, body.encode(), headers, content_type="text/event-stream")
        self._send(200, message, headers)


class FakeServer:
    def __init__(self) -> None:
        self.state = FakeOpp()
        handler = type("H", (_Handler,), {})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        handler.state = self.state
        handler.base = self.base
        self.url = f"{self.base}/mcp"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "FakeServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
