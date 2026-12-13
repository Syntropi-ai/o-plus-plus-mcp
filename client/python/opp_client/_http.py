"""One small stdlib HTTP helper shared by auth and transport.

Redirects are never followed, so a bearer token or assertion is never replayed to
another origin. Network failures become retryable ``OppTransportError``s; HTTP error
statuses are returned to the caller, which owns their meaning.
"""
from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from .errors import OppTransportError

USER_AGENT = "opp-client-python/0"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx comes back as its own status: never followed, so its Location is never read either."""

    def _keep(self, req, fp, code, msg, headers):  # noqa: D401 - urllib hook
        return None

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _keep


_OPENER = urllib.request.build_opener(_NoRedirect)


@dataclass
class HttpResponse:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes

    def header(self, name: str) -> Optional[str]:
        return self.headers.get(name.lower())

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8", errors="replace")) if self.body.strip() else None
        except (ValueError, RecursionError) as exc:  # any unreadable body: bad JSON, the digit limit, deep nesting
            raise OppTransportError("invalid_response", "The server returned invalid JSON.",
                                    status=self.status) from exc


def request(method: str, url: str, *, headers: Optional[Mapping[str, str]] = None,
            body: Optional[bytes] = None, timeout: float = 60.0) -> HttpResponse:
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", USER_AGENT)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return HttpResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
        except urllib.error.HTTPError as exc:  # its body is read under the same mapping below
            payload = exc.read() if exc.fp is not None else b""
            return HttpResponse(exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, payload)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as exc:  # HTTPException: IncompleteRead, BadStatusLine, LineTooLong...
        reason = getattr(exc, "reason", exc)
        # Refused or unresolvable: the request never left this machine, so it cannot have run.
        not_sent = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
        raise OppTransportError("network_error", f"Could not reach {urllib.parse.urlsplit(url).netloc}: {reason}",
                                retryable=True, details={"not_sent": True} if not_sent else None) from exc


def post_json(url: str, payload: Mapping[str, Any], *, timeout: float = 30.0) -> HttpResponse:
    return request("POST", url, headers={"Content-Type": "application/json", "Accept": "application/json"},
                   body=json.dumps(payload).encode("utf-8"), timeout=timeout)


def post_form(url: str, form: Mapping[str, str], *, timeout: float = 30.0) -> HttpResponse:
    return request("POST", url, headers={"Content-Type": "application/x-www-form-urlencoded",
                                         "Accept": "application/json"},
                   body=urllib.parse.urlencode(form).encode("ascii"), timeout=timeout)


def get_json(url: str, *, timeout: float = 20.0) -> Any:
    resp = request("GET", url, headers={"Accept": "application/json"}, timeout=timeout)
    if resp.status != 200:
        raise OppTransportError("discovery_failed", f"GET {url} returned HTTP {resp.status}.",
                                status=resp.status, retryable=resp.status >= 500 or resp.status == 429)
    return resp.json()
