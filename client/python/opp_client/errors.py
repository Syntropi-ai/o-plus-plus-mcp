"""Errors raised by the O++ client.

Every error the transport and sign-in raise is an ``OppError``. A generated method that rejects its
arguments before sending raises ``InputValidationError`` (a ``ValueError``) instead. Callers usually
catch one of:

* ``OppToolError``: the server refused or failed a tool call. ``code`` is the server's
  stable error code (``not_found``, ``rate_limited``, ``content_key_conflict``...).
  ``retryable`` is True only when the server said so; the transport has already
  retried those with the same arguments (and so the same ``idempotency_key``).
* ``OppAuthError``: sign-in is missing, expired or refused (``not_signed_in``,
  ``expired_token``, ``access_denied``, ``unauthorized``, ``insufficient_scope``...).
* ``OppTransportError``: the request did not get a usable answer (network failure,
  HTTP 5xx/429, malformed response). ``retryable`` says whether repeating it is safe; a call
  that may have run but was not safe to repeat raises ``outcome_unknown`` with ``retryable`` False.

Messages never contain tokens, assertions or other secrets.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional


# The longest wait a server's answer can set: a caller sleeps exactly retry_after, so it must suit time.sleep.
MAX_WAIT_SECONDS = 3600.0


def usable_wait(value: Any) -> Optional[float]:
    """Seconds a server asked us to wait: a number above 0, held to at most MAX_WAIT_SECONDS (so an infinite or
    huge wait is still "a long time", which a caller may decline to wait for). Anything else (a boolean, 0 or
    less, NaN, unreadable) means no wait was given."""
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return min(seconds, MAX_WAIT_SECONDS) if seconds > 0 else None  # NaN is not > 0


class OppError(Exception):
    """Base class for every error the O++ transport and sign-in raise. ``retry_after`` is whatever wait the server
    sent; it is kept only when usable_wait accepts it, so every reader of it can sleep that long."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 retry_after: Any = None, details: Optional[Mapping[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = usable_wait(retry_after)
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


def text_or(value: Any, default: str) -> str:
    """``value`` if it is a non-empty string, else ``default``."""
    return value if isinstance(value, str) and value else default


def tool_error_from_payload(payload: Mapping[str, Any]) -> OppToolError:
    """Build the error from the server's bounded ``{"error": {...}}`` tool-error projection."""
    nested = payload.get("error")
    error: Mapping[str, Any] = nested if isinstance(nested, Mapping) else payload
    code = text_or(error.get("code"), "tool_error")
    message = text_or(error.get("message"), "The tool call failed.")
    details = {k: v for k, v in error.items() if k not in ("code", "message")}
    return OppToolError(code, message, retryable=error.get("retryable") is True,
                        retry_after=error.get("retry_after_seconds"), details=details)


def tool_error_from_jsonrpc(error: Mapping[str, Any]) -> OppToolError:
    """Build the error from a JSON-RPC ``error`` member (protocol-level refusal)."""
    raw = error.get("code")
    code = _JSONRPC_CODES.get(raw, f"jsonrpc_{raw}") if isinstance(raw, int) else str(raw or "jsonrpc_error")
    message = text_or(error.get("message"), "The request failed.")
    details: Dict[str, Any] = {"jsonrpc_code": raw}  # the raw code, so a proxy can forward the error unchanged
    if error.get("data") is not None:
        details["data"] = error["data"]
    return OppToolError(code, message, retryable=False, details=details)
