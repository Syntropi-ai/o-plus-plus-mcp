"""Errors raised by the O++ client.

Every error the client raises is an ``OppError``. Callers usually catch one of:

* ``OppToolError``: the server refused or failed a tool call. ``code`` is the server's
  stable error code (``not_found``, ``rate_limited``, ``content_key_conflict``...).
  ``retryable`` is True only when the server said so; the transport has already
  retried those with the same arguments (and so the same ``idempotency_key``).
* ``OppAuthError``: sign-in is missing, expired or refused (``not_signed_in``,
  ``expired_token``, ``access_denied``, ``unauthorized``, ``insufficient_scope``...).
* ``OppTransportError``: the request did not get a usable answer (network failure,
  HTTP 5xx/429, malformed response). ``retryable`` says whether repeating it is safe.

Messages never contain tokens, assertions or other secrets.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional


class OppError(Exception):
    """Base class for every error the O++ client raises."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 retry_after: Optional[float] = None, details: Optional[Mapping[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after
        self.details = dict(details or {})

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class OppToolError(OppError):
    """A tool call returned an error result (``isError``) or a JSON-RPC error."""


class OppAuthError(OppError):
    """Sign-in or token exchange failed; the caller must sign in again or fix credentials."""


class OppTransportError(OppError):
    """No usable answer: network failure, unexpected HTTP status or malformed response."""

    def __init__(self, code: str, message: str, *, status: Optional[int] = None, **kwargs: Any):
        super().__init__(code, message, **kwargs)
        self.status = status


_JSONRPC_CODES = {
    -32700: "parse_error",
    -32600: "invalid_request",
    -32601: "method_not_found",
    -32602: "invalid_params",
    -32603: "internal_error",
}


def tool_error_from_payload(payload: Mapping[str, Any]) -> OppToolError:
    """Build the error from the server's bounded ``{"error": {...}}`` tool-error projection."""
    error = payload.get("error") if isinstance(payload.get("error"), Mapping) else payload
    code = error.get("code") if isinstance(error.get("code"), str) else "tool_error"
    message = error.get("message") if isinstance(error.get("message"), str) else "The tool call failed."
    retry_after = error.get("retry_after_seconds")
    retry_after = float(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else None
    details = {k: v for k, v in error.items() if k not in ("code", "message")}
    return OppToolError(code, message, retryable=error.get("retryable") is True,
                        retry_after=retry_after, details=details)


def tool_error_from_jsonrpc(error: Mapping[str, Any]) -> OppToolError:
    """Build the error from a JSON-RPC ``error`` member (protocol-level refusal)."""
    raw = error.get("code")
    code = _JSONRPC_CODES.get(raw, f"jsonrpc_{raw}") if isinstance(raw, int) else str(raw or "jsonrpc_error")
    message = error.get("message") if isinstance(error.get("message"), str) else "The request failed."
    details: dict = {"jsonrpc_code": raw}  # the raw code, so a proxy can forward the error unchanged
    if error.get("data") is not None:
        details["data"] = error["data"]
    return OppToolError(code, message, retryable=False, details=details)
