"""The one place the CLI touches the O++ Python client (opp_client, SYN-301/302).

Plan, apply and approve make every call through the generated `OppTools`, so
arguments are checked against each tool's input schema before anything is
sent. The stdio proxy forwards raw JSON-RPC through `Transport.request`, and
the event runner calls the Events tools by name (below). If the client's names
change, only this file changes.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Mapping

from opp_client import (PROTOCOL_VERSION, AgentCredentialAuth, CredentialStore, DeviceCodeAuth, InputValidationError,
                        OppAuthError, OppError, OppToolError, OppTools, ToolTransport, Transport)

from . import __version__

__all__ = ["PROTOCOL_VERSION", "InputValidationError", "OppAuthError", "OppError", "OppToolError", "OppTools", "ToolTransport", "Transport", "agent_transport",
           "call_tool_raw", "check_arguments", "list_tools", "agent_status", "login_agent", "login_owner", "owner_transport", "server_host"]

# Events go through the generated OppTools.space_set_event_subscription / space_pull_events (SYN-300), which
# check arguments against the tool schema and mark both calls safe to retry.
# 25 s is the server's maximum wait_ms for a pull, so the CLI never asks for more.
EVENTS_PULL_WAIT_MS = 25_000
# A held pull must not time out on the client first: wait_ms plus 10 s of headroom.
EVENTS_PULL_CALL_TIMEOUT_SECONDS = EVENTS_PULL_WAIT_MS / 1000 + 10



def with_pull_timeout(transport: Transport) -> Transport:
    """The client's timeout is per connection; keep it above a held pull (never lower it)."""
    transport.timeout = max(transport.timeout, EVENTS_PULL_CALL_TIMEOUT_SECONDS)
    return transport


def _transport(server: str, auth: Any) -> Transport:
    return Transport(server, auth, client_name="opp", client_version=__version__)


def owner_transport(server: str) -> Transport:
    """The account owner, signed in with the device-code flow (`opp login`)."""
    return _transport(server, DeviceCodeAuth(server, client_name="opp"))


def agent_transport(server: str, name: str) -> Transport | None:
    """A linked agent signed in with `opp agent login <name>`, or None if it hasn't."""
    auth = AgentCredentialAuth(server, agent_name=name)
    return with_pull_timeout(_transport(server, auth)) if auth.has_credential() else None


def login_owner(server: str) -> None:
    DeviceCodeAuth(server, client_name="opp").login()


def agent_status(server: str, name: str) -> dict[str, Any]:
    """The saved registration's status, read from disk only: nothing is sent."""
    return AgentCredentialAuth(server, agent_name=name).status()


# A claim the person can simply retry: a wrong or not yet confirmed code.
_CLAIM_RETRY_CODES = frozenset({"invalid_user_code", "claim_not_confirmed"})
# A registration that already existed and can never be claimed now (an expired, refused or used claim token).
_CLAIM_GONE_CODES = frozenset({"invalid_claim_token", "claim_expired", "not_claimable", "access_denied"})


def login_agent(server: str, name: str, *, replace: bool = False,
                read_code: Callable[[str], str] | None = None) -> dict[str, Any]:
    """Register the agent if needed and have its person claim it; returns the client's status. With replace, a
    saved registration is swapped for a new one only once that one is claimed and the old one revoked (_replace).
    read_code reads the code from the claim page."""
    auth = AgentCredentialAuth(server, agent_name=name)
    if replace and auth.has_credential():
        return _replace(auth, read_code)
    existed = auth.has_credential()
    try:
        return auth.login(read_code=read_code)
    except OppError as error:
        if not existed or error.code not in _CLAIM_GONE_CODES:
            raise
        raise OppAuthError(error.code, f"{error.message} The saved registration can't be claimed; start over with "
                           f"`opp agent login {name} --replace`.") from error


def _registration_id(record: Mapping[str, Any] | None) -> Any:
    return ((record or {}).get("registration") or {}).get("id")


def _side(auth: AgentCredentialAuth, label: str) -> AgentCredentialAuth:
    """The same agent on a hidden file beside its credential (no agent name can start with a dot). It shares the
    credential's lock, so no lock file of its own is left behind; no caller holds that lock while it locks."""
    path = auth.store.path
    store = CredentialStore(path.with_name(f".{path.stem}.{label}.json"))
    store.lock_path = auth.store.lock_path
    return AgentCredentialAuth(auth.resource, agent_name=auth.agent_name, store=store)


def _pending(auth: AgentCredentialAuth, working: Any) -> AgentCredentialAuth:
    """The new registration waiting to be claimed, named for the working registration it replaces: a side file
    left for a registration that is no longer the working one is stale, and is never swapped in."""
    marker = "".join(c for c in str(working) if c.isalnum() or c == "_") or "none"
    return _side(auth, f"replacing-{marker}")


def _discard(auth: AgentCredentialAuth, side: AgentCredentialAuth) -> None:
    """Best effort: revoke a side file's registration (no lock held over the request), then delete the file."""
    try:
        record = side.store.read()
        if record is not None:
            auth.revoke_registration(record)
    except Exception:  # noqa: BLE001 - never claimed or never swapped in; deleting it is what matters
        pass
    side.store.path.unlink(missing_ok=True)


def _replace(auth: AgentCredentialAuth, read_code: Callable[[str], str] | None) -> dict[str, Any]:
    """Claim a new registration in a side file while the working credential stays in place. Then, under the
    credential's lock, revoke the old registration and move the new one over it in one rename. A revoke that may
    yet succeed (network, 5xx, Ctrl-C) swaps nothing and keeps the claimed side file, so --replace again resumes
    and retries; a refused one (already revoked, unknown) still swaps, and says so."""
    auth.store.path.with_name(f".{auth.store.path.stem}.retired.json").unlink(missing_ok=True)  # opp 2e6544fa's
    pending = _pending(auth, _registration_id(auth.store.read()))
    for stale in auth.store.path.parent.glob(f".{auth.store.path.stem}.replacing-*.json"):
        if stale != pending.store.path:  # left for a registration that is no longer the working one
            _discard(auth, _side(auth, stale.stem.split(".", 2)[2]))
    pending_id = _registration_id(pending.store.read())
    try:
        claimed_id = pending.login(read_code=read_code)["registration_id"] or pending_id
    except OppError as error:
        if pending_id is not None and _registration_id(auth.store.read()) == pending_id:  # another run swapped it in
            return {**auth.status(), "old_registration_id": None, "swapped_by_another_run": True}
        if error.code not in _CLAIM_GONE_CODES:
            raise
        _discard(auth, pending)
        raise OppAuthError(error.code, f"{error.message} The new registration waiting to be claimed can't be "
                           "claimed, so opp discarded it; run --replace again to start a new one.") from error
    refused = None
    with auth.store.locked():
        old = auth.store.read()
        if not pending.store.path.exists():
            if _registration_id(old) == claimed_id:  # another run resumed the same claim and swapped it in first
                return {**auth.status(), "old_registration_id": None, "swapped_by_another_run": True}
            raise OppAuthError("replace_superseded", "Another --replace changed this agent's registration meanwhile; "
                               "run --replace again.")
        if old is not None:
            try:
                auth.revoke_registration(old)
            except OppError as error:
                if error.retryable:
                    raise OppAuthError(error.code, f"The old registration {_registration_id(old)} could not be "
                                       f"revoked yet ({error.message}), so nothing was swapped; the new one is "
                                       "claimed and kept. Run --replace again to retry.") from error
                refused = error.code  # already revoked, or unknown to the provider: nothing left to revoke
        os.replace(pending.store.path, auth.store.path)
    return {**auth.status(), "old_registration_id": _registration_id(old), "revoke_refused": refused}


def server_host(server: str) -> str:
    """The key for per-server local state: the credential store's own directory name for this server."""
    return CredentialStore.for_resource(server, "opp").path.parent.name


def list_tools(transport: Any) -> list[dict[str, Any]]:
    """tools/list for the stdio proxy, all pages."""
    return transport.list_tools()


def call_tool_raw(transport: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The full tools/call result (content, structuredContent, isError) for the stdio proxy."""
    return transport.request("tools/call", {"name": name, "arguments": arguments})


def jsonrpc_error(error: OppError) -> dict[str, Any]:
    """An OppError as the JSON-RPC error the server sent: raw code and data intact.

    Errors that never were JSON-RPC (HTTP, sign-in, network) become -32603 with
    the client's code, retryability and retry-after in data.
    """
    details = error.details if isinstance(error.details, dict) else {}
    upstream = details.get("data")
    raw = details.get("jsonrpc_code")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return {"code": raw, "message": error.message, **({"data": upstream} if upstream is not None else {})}
    data: dict[str, Any] = {"code": error.code, "retryable": error.retryable}
    if error.retry_after is not None:
        data["retry_after_seconds"] = error.retry_after
    if upstream is not None:
        data["data"] = upstream  # never drop what the server sent
    return {"code": -32603, "message": error.message, "data": data}


def server_instructions(transport: Transport) -> str | None:
    """The upstream server's initialize instructions; set once the transport has opened its session."""
    return transport.instructions


class _NoSend:
    """A transport that sends nothing: OppTools checks the arguments, then this records them."""

    def call_tool(self, name: str, arguments: dict[str, Any], *, idempotent: bool | None = None) -> dict[str, Any]:
        return {}


def check_arguments(tool: str, arguments: dict[str, Any]) -> None:
    """Raise InputValidationError if `tool` would refuse these arguments; nothing is sent."""
    getattr(OppTools(_NoSend()), tool)(**arguments)  # type: ignore[arg-type]
