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


def login_agent(server: str, name: str, *, replace: bool = False,
                read_code: Callable[[str], str] | None = None) -> dict[str, Any]:
    """Register the agent if needed and have its person claim it; returns the client's status.
    With replace, a saved registration is swapped for a new one only once that one is claimed (see _replace).
    read_code reads the code from the claim page."""
    auth = AgentCredentialAuth(server, agent_name=name)
    leftover = _revoke_retired(auth)
    if replace and leftover is not None:
        raise OppAuthError("retired_not_revoked", f"An earlier --replace left {_side(auth, 'retired').store.path}, "
                           f"whose registration could not be revoked ({leftover}); run --replace again to retry it.")
    if replace and auth.has_credential():
        return _replace(auth, read_code)
    return auth.login(read_code=read_code)


def _registration_id(record: Mapping[str, Any] | None) -> Any:
    return ((record or {}).get("registration") or {}).get("id")


def _revoke_retired(auth: AgentCredentialAuth) -> str | None:
    """Revoke the agent's retired credential and delete it; None when there is none left. A failed revoke keeps
    the file for the next run (an interrupted one, by Ctrl-C or kill, is simply still there).

    The retired copy is written before the rename that swaps the new credential in, so a run that dies between
    the two leaves a copy of the *working* credential: under the credential's lock, a copy whose registration is
    the live one is deleted, never revoked."""
    retired = _side(auth, "retired")
    if not retired.store.path.exists():
        return None
    with auth.store.locked():
        record = retired.store.read()
        if record is None:
            return None
        if _registration_id(record) == _registration_id(auth.store.read()) or not record.get("revocation_endpoint"):
            retired.store.path.unlink(missing_ok=True)  # the working one, or nothing can revoke it: no copy kept
            return None
    try:
        retired.revoke()  # deletes the file once the provider has revoked it
    except Exception as error:  # noqa: BLE001 - reported, and the file is kept for the next run
        return getattr(error, "code", type(error).__name__)
    return None


def _side(auth: AgentCredentialAuth, label: str) -> AgentCredentialAuth:
    """The same agent on a hidden file beside its credential (no agent name can start with a dot)."""
    path = auth.store.path
    return AgentCredentialAuth(auth.resource, agent_name=auth.agent_name,
                               store=CredentialStore(path.with_name(f".{path.stem}.{label}.json")))


def _replace(auth: AgentCredentialAuth, read_code: Callable[[str], str] | None) -> dict[str, Any]:
    """Register and claim the new registration in a side file while the working credential stays in place, then
    move it over the credential in one rename and revoke the old registration (best effort). A claim the person
    abandons leaves the working credential as it was; the next --replace resumes the side file's registration."""
    pending, retired = _side(auth, "replacing"), _side(auth, "retired")
    pending.login(read_code=read_code)
    with auth.store.locked():
        if not pending.store.path.exists():  # a concurrent --replace swapped this same registration in already
            return {**auth.status(), "old_registration_id": None, "revoke_error": None, "swapped_by_another_run": True}
        old = auth.store.read()
        if old is not None:
            retired.store.write(old)  # taken under the lock; _revoke_retired skips it if the rename never happens
        os.replace(pending.store.path, auth.store.path)
    replaced: dict[str, Any] = {"old_registration_id": ((old or {}).get("registration") or {}).get("id"),
                                "revoke_error": None}
    if old is not None:
        if not old.get("revocation_endpoint"):
            replaced["revoke_error"] = "no revocation endpoint"
            retired.store.path.unlink(missing_ok=True)  # nothing can revoke it, so keep no copy of the secret
        else:
            replaced["revoke_error"] = _revoke_retired(auth)  # a failure keeps the file: the next login retries
    return {**auth.status(), **replaced}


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
