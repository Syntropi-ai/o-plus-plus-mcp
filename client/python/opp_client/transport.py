"""MCP streamable-HTTP transport for the O++ client.

``Transport.call_tool(name, arguments)`` returns the tool's ``structuredContent`` or raises
an ``OppError``. The transport owns everything below that line:

* MCP session: ``initialize`` on first use, ``Mcp-Session-Id`` and the negotiated protocol
  version on every request, one transparent re-initialize if the server forgets the session.
* Auth: the provider's bearer token on every request; on HTTP 401 the provider refreshes
  once and the request is repeated once.
* Retries, with exponential backoff and jitter, only when repeating is safe:
  - the server marked the tool error ``retryable`` (it then honours ``retry_after_seconds``);
  - HTTP 429 (the request was refused, not run), honouring ``Retry-After``;
  - HTTP 5xx or a network failure, but for ``tools/call`` only when the call carries an
    ``idempotency_key`` or the caller passed ``idempotent=True``. The generated client passes
    it for tools whose ``readOnlyHint`` or ``idempotentHint`` is set.
  Every retry sends the identical arguments, so a write keeps its ``idempotency_key``.
* Paging: ``paginate()`` follows ``next_cursor`` until the server says there is no more.
"""
from __future__ import annotations

import itertools
import json
import random
import threading
import time
import uuid
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

from . import _http
from .auth import AuthProvider, require_https
from .errors import (OppAuthError, OppError, OppToolError, OppTransportError, text_or, tool_error_from_jsonrpc,
                     tool_error_from_payload)

PROTOCOL_VERSION = "2025-06-18"


def new_idempotency_key(prefix: str = "opp") -> str:
    """A fresh key for one logical write. Reuse it only to retry that same write."""
    return f"{prefix}-{uuid.uuid4().hex}"


def has_idempotency_key(arguments: Optional[Mapping[str, Any]]) -> bool:
    """True only for a non-empty string key; ``None`` is dropped from the JSON and protects nothing."""
    key = (arguments or {}).get("idempotency_key")
    return isinstance(key, str) and key != ""


def _repeatable(method: str, arguments: Optional[Mapping[str, Any]], idempotent: Optional[bool]) -> bool:
    """Whether a request may be sent again after an ambiguous (5xx or network) failure."""
    if idempotent is not None:
        return idempotent
    return method != "tools/call" or has_idempotency_key(arguments)


def _retry_after_header(value: Optional[str]) -> Optional[float]:
    """Retry-After as sent: seconds, or an HTTP date as seconds from now. OppError keeps only a usable wait."""
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_challenge(header: Optional[str]) -> Dict[str, str]:
    """The ``key="value"`` parameters of a ``WWW-Authenticate: Bearer`` challenge."""
    out: Dict[str, str] = {}
    if not header:
        return out
    for part in header.split(" ", 1)[-1].split(","):
        if "=" in part:
            key, _, value = part.strip().partition("=")
            out[key.strip()] = value.strip().strip('"')
    return out


class Transport:
    """One MCP connection to an O++ endpoint (e.g. ``https://qa.agent.syntropi.ai/mcp``). Thread-safe."""

    def __init__(self, url: str, auth: Optional[AuthProvider] = None, *, client_name: str = "opp-client",
                 client_version: str = "0", timeout: float = 120.0, max_attempts: int = 5,
                 base_delay: float = 0.5, max_delay: float = 30.0, max_retry_wait: float = 120.0,
                 sleep: Callable[[float], None] = time.sleep, rand: Callable[[], float] = random.random):
        self.url = require_https(url, "The O++ server URL")
        self.auth = auth
        self.client_info = {"name": client_name, "version": client_version}
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retry_wait = max_retry_wait
        self._sleep = sleep
        self._rand = rand
        self._ids = itertools.count(1)
        self._session_lock = threading.Lock()
        self._session_id: Optional[str] = None
        self._protocol_version = PROTOCOL_VERSION
        self._initialized = False
        self.server_info: Optional[Dict[str, Any]] = None
        self.instructions: Optional[str] = None  # the server's initialize instructions, e.g. for a proxy to forward

    # ------------------------------------------------------------ public API

    def call_tool(self, name: str, arguments: Optional[Mapping[str, Any]] = None, *,
                  idempotent: Optional[bool] = None) -> Dict[str, Any]:
        """Call a tool and return its ``structuredContent``.

        ``idempotent=True`` allows retries after 5xx and network failures; the generated client
        passes it for tools whose ``readOnlyHint`` or ``idempotentHint`` is set. Otherwise only
        calls that carry a non-empty ``idempotency_key`` are repeated after an ambiguous failure.
        """
        args = dict(arguments or {})
        safe = _repeatable("tools/call", args, idempotent)
        attempt = 0
        while True:
            attempt += 1
            try:
                result = self._request("tools/call", {"name": name, "arguments": args}, safe=safe)
                if result.get("isError"):
                    raise self._tool_error(result)
                return self._structured(result)
            except OppToolError as exc:
                if not exc.retryable or attempt >= self.max_attempts:
                    raise
                self._backoff(attempt, exc)

    def paginate(self, name: str, arguments: Optional[Mapping[str, Any]] = None, cursor_field: str = "cursor",
                 next_field: str = "next_cursor", items_field: Optional[str] = None, *,
                 max_pages: Optional[int] = None, idempotent: Optional[bool] = None) -> Iterator[Any]:
        """Yield each page (or each item of ``items_field``) until the server has no more.

        Stops when ``next_field`` is empty, ``has_more`` is false, or the cursor stops
        moving (some O++ reads keep ``next_cursor`` set on the last page).
        """
        args = dict(arguments or {})
        seen = {args.get(cursor_field)} if args.get(cursor_field) else set()
        pages = 0
        while True:
            page = self.call_tool(name, args, idempotent=idempotent)
            pages += 1
            if items_field is None:
                yield page
            else:
                yield from page.get(items_field) or []
            cursor = page.get(next_field)
            if not cursor or page.get("has_more") is False or cursor in seen:
                return
            if max_pages is not None and pages >= max_pages:
                return
            seen.add(cursor)
            args[cursor_field] = cursor

    def request(self, method: str, params: Optional[Mapping[str, Any]] = None, *,
                idempotent: Optional[bool] = None) -> Dict[str, Any]:
        """Send one raw JSON-RPC request and return its ``result`` unchanged (e.g. for a proxy).

        Session, auth refresh and transport-level retries apply as for ``call_tool``. A
        ``tools/call`` result is returned as is, ``isError`` included, and is not retried on a
        tool error. ``tools/call`` is repeated after 5xx/network failures only with an
        ``idempotency_key`` in its arguments or ``idempotent=True``; other methods always.
        """
        params = dict(params or {})
        return self._request(method, params, safe=_repeatable(method, params.get("arguments"), idempotent))

    def list_tools(self) -> List[Dict[str, Any]]:
        """Every tool the server advertises to this caller, following ``nextCursor``."""
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen: set = set()
        while True:
            result = self._request("tools/list", {"cursor": cursor} if cursor else {}, safe=True)
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen:
                return tools
            seen.add(cursor)

    def close(self) -> None:
        """End the MCP session on the server, if one was opened."""
        with self._session_lock:
            session, self._session_id, self._initialized = self._session_id, None, False
        if session:
            try:
                _http.request("DELETE", self.url, headers=self._headers(None, session), timeout=10)
            except OppError:
                pass

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------ JSON-RPC

    def _request(self, method: str, params: Mapping[str, Any], *, safe: bool) -> Dict[str, Any]:
        """One JSON-RPC request with session, auth and transport-level retries."""
        attempt = 0
        while True:
            attempt += 1
            progress = {"sent": False}  # set only while the call itself is on the wire
            try:
                self._ensure_session()
                return self._exchange(method, params, progress)
            except OppTransportError as exc:
                may_have_run = progress["sent"] and not exc.details.get("not_sent")
                if exc.retryable and may_have_run and not safe and exc.status != 429:
                    raise OppTransportError(  # it may have run: repeating it is not known to be safe
                        "outcome_unknown", f"{exc.message} The request may have run, so it was not repeated.",
                        status=exc.status, details={**exc.details, "cause": exc.code}) from exc
                if not exc.retryable or attempt >= self.max_attempts:
                    raise
                self._backoff(attempt, exc)

    def _exchange(self, method: str, params: Mapping[str, Any], progress: Dict[str, bool]) -> Dict[str, Any]:
        """Send once, refreshing auth once on 401 and re-initializing once on a lost session.

        ``progress["sent"]`` is True only while the call may have reached the server: a token
        refresh or re-initialize failure, or a 401/404 answer, means it did not run.
        """
        refreshed = reinitialized = False
        token = self.auth.token() if self.auth else None
        while True:
            request_id = next(self._ids)
            progress["sent"] = True
            resp = self._post({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}, token)
            if resp.status in (401, 404):
                progress["sent"] = False  # refused before running
            if resp.status == 401 and self.auth is not None and not refreshed:
                refreshed = True
                token = self.auth.token(force_refresh=True)
                if token:
                    continue
            if resp.status == 404 and self._session_id and not reinitialized:
                reinitialized = True
                with self._session_lock:
                    self._session_id, self._initialized = None, False
                self._ensure_session()
                continue
            message = self._message(resp, request_id)
            if "error" in message:
                raise tool_error_from_jsonrpc(message["error"])
            result = message.get("result")
            if not isinstance(result, dict):
                raise OppTransportError("invalid_response", f"{method} returned no result object.", status=resp.status)
            return result

    def _ensure_session(self) -> None:
        if self._initialized:
            return
        with self._session_lock:
            if self._initialized:
                return
            token = self.auth.token() if self.auth else None
            body = {"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize", "params": {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": self.client_info}}
            resp = self._post(body, token, session=None)
            if resp.status == 401 and self.auth is not None:
                token = self.auth.token(force_refresh=True)
                resp = self._post(body, token, session=None)
            message = self._message(resp, body["id"])
            if "error" in message:
                raise tool_error_from_jsonrpc(message["error"])
            result = message.get("result") or {}
            self._session_id = resp.header("mcp-session-id")
            self._protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
            self.server_info = result.get("serverInfo")
            self.instructions = result.get("instructions") if isinstance(result.get("instructions"), str) else None
            note = self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, token)
            if note.status >= 400 and note.status not in (404, 405):
                self._message(note, None)  # raises the mapped error
            self._initialized = True

    # ------------------------------------------------------------ HTTP

    def _headers(self, token: Optional[str], session: Optional[str]) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self._protocol_version}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if session:
            headers["Mcp-Session-Id"] = session
        return headers

    _UNSET: Any = object()

    def _post(self, message: Mapping[str, Any], token: Optional[str], session: Any = _UNSET) -> _http.HttpResponse:
        session_id = self._session_id if session is Transport._UNSET else session
        return _http.request("POST", self.url, headers=self._headers(token, session_id),
                             body=json.dumps(message).encode("utf-8"), timeout=self.timeout)

    def _message(self, resp: _http.HttpResponse, request_id: Optional[int]) -> Dict[str, Any]:
        """The JSON-RPC response for ``request_id``, or the HTTP failure mapped to an ``OppError``."""
        if resp.status in (401, 403):
            raise self._auth_error(resp)
        if resp.status == 429 or resp.status >= 500:
            raise OppTransportError("rate_limited" if resp.status == 429 else "server_error",
                                    f"O++ returned HTTP {resp.status}.", status=resp.status, retryable=True,
                                    retry_after=_retry_after_header(resp.header("retry-after")))
        if resp.status >= 300 and resp.status != 202:
            body = self._json_or_none(resp)
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and isinstance(error.get("code"), int):
                raise tool_error_from_jsonrpc(error)
            fields: Mapping[str, Any] = error if isinstance(error, dict) else {}
            code = text_or(fields.get("code"), f"http_{resp.status}")
            message = text_or(fields.get("message"), f"O++ returned HTTP {resp.status}.")
            raise OppTransportError(code, message, status=resp.status)
        if request_id is None:
            return {}
        content_type = (resp.header("content-type") or "").lower()
        if "text/event-stream" in content_type:
            return self._sse_message(resp, request_id)
        body = self._json_or_none(resp)
        if isinstance(body, list):  # a batch: pick ours
            body = next((m for m in body if isinstance(m, dict) and m.get("id") == request_id), None)
        if not isinstance(body, dict):
            raise OppTransportError("invalid_response", "O++ returned no JSON-RPC response.", status=resp.status)
        return body

    @staticmethod
    def _json_or_none(resp: _http.HttpResponse) -> Any:
        try:
            return resp.json()
        except OppTransportError:
            return None

    @staticmethod
    def _sse_message(resp: _http.HttpResponse, request_id: int) -> Dict[str, Any]:
        text = resp.body.decode("utf-8", errors="replace").replace("\r\n", "\n")  # a cut stream may end mid-character
        for block in text.split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.split("\n") if line.startswith("data:"))
            if not data:
                continue
            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id and ("result" in message or "error" in message):
                return message
        raise OppTransportError("network_error", "The event stream ended without a response (cut off?).",
                                status=resp.status, retryable=True)

    def _auth_error(self, resp: _http.HttpResponse) -> OppAuthError:
        challenge = _parse_challenge(resp.header("www-authenticate"))
        body = self._json_or_none(resp)
        error = body.get("error") if isinstance(body, dict) else None
        code = (error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else None) \
            or challenge.get("error") or ("unauthorized" if resp.status == 401 else "forbidden")
        message = (error.get("message") if isinstance(error, dict) and error.get("message") else None) \
            or challenge.get("error_description") \
            or ("Sign-in required or expired." if resp.status == 401 else "This identity lacks the grant for that tool.")
        details: Dict[str, Any] = {"status": resp.status}
        if challenge.get("resource_metadata"):
            details["resource_metadata"] = challenge["resource_metadata"]
        return OppAuthError(code, message, details=details)

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _tool_error(result: Mapping[str, Any]) -> OppToolError:
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and isinstance(structured.get("error"), dict):
            return tool_error_from_payload(structured)
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    payload = json.loads(item.get("text") or "")
                except json.JSONDecodeError:
                    return OppToolError("tool_error", str(item.get("text") or "The tool call failed."))
                if isinstance(payload, dict):
                    return tool_error_from_payload(payload)
        return OppToolError("tool_error", "The tool call failed.")

    @staticmethod
    def _structured(result: Mapping[str, Any]) -> Dict[str, Any]:
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
        joined = "\n".join(texts)
        try:
            parsed = json.loads(joined) if joined else {}
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"text": joined}

    def _backoff(self, attempt: int, exc: OppError) -> None:
        if exc.retry_after is not None and exc.retry_after > self.max_retry_wait:
            raise exc
        ceiling = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        delay = ceiling / 2 + self._rand() * ceiling / 2  # equal jitter: spread out, never zero
        self._sleep(max(delay, exc.retry_after or 0.0))
