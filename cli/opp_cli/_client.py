"""The one place the CLI touches the O++ Python client (opp_client, SYN-301/302).

Plan, apply and approve make every call through the generated `OppTools`, so
arguments are checked against each tool's input schema before anything is
sent. The stdio proxy forwards raw JSON-RPC through `Transport.request`, and
the event runner calls the Events tools by name (below). If the client's names
change, only this file changes.
"""

from __future__ import annotations

from typing import Any, Callable

from opp_client import (PROTOCOL_VERSION, AgentCredentialAuth, CredentialStore, DeviceCodeAuth, InputValidationError,
                        OppAuthError, OppError, OppToolError, OppTools, ToolTransport, Transport)

from . import __version__

__all__ = ["PROTOCOL_VERSION", "InputValidationError", "OppAuthError", "OppError", "OppToolError", "OppTools", "ToolTransport", "Transport", "agent_transport",
           "call_tool_raw", "check_arguments", "list_tools", "login_agent", "login_owner", "owner_transport", "server_host"]

# TODO(o_plus_plus #579): call these through OppTools once #579 is live and in client/spec/tools-list.json.
# SYN-300 contract (o_plus_plus #579, src/cloud/space-events-mcp.ts): Events as tools with pull delivery.
# One owner for these names and argument shapes.
EVENTS_SUBSCRIBE = "space_set_event_subscription"
EVENTS_PULL = "space_pull_events"
# 25 s is the server's maximum wait_ms for a pull (#579), so the CLI never asks for more.
EVENTS_PULL_WAIT_MS = 25_000
# A held pull must not time out on the client first: wait_ms plus 10 s of headroom.
EVENTS_PULL_CALL_TIMEOUT_SECONDS = EVENTS_PULL_WAIT_MS / 1000 + 10


# Setting a subscription to the same state and pulling are both safe to repeat after an ambiguous failure.
# This is a second retry rule beside the generated one, kept only until #579 is in client/spec/tools-list.json:
# lead-c1's generator then retries a tool whose annotations say readOnlyHint or idempotentHint, which covers
# both calls, and this constant goes with the TODO above.
EVENTS_IDEMPOTENT = True


def events_subscribe_arguments(name: str) -> dict[str, Any]:
    """Subscribe (or renew) one event name with pull delivery."""
    return {"name": name, "subscribed": True, "delivery": {"mode": "pull"}}


def events_pull_arguments(names: list[str], cursor: str | None) -> dict[str, Any]:
    """cursor null returns at once, reporting every active event as changed; then wait up to EVENTS_PULL_WAIT_MS."""
    return {"names": list(names), "cursor": cursor, "wait_ms": 0 if cursor is None else EVENTS_PULL_WAIT_MS}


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


def login_agent(server: str, name: str, *, replace: bool = False,
                read_code: Callable[[str], str] | None = None) -> dict[str, Any]:
    """Register the agent if needed (a new registration with replace) and have its person claim it;
    returns the client's status. read_code reads the code from the claim page."""
    auth = AgentCredentialAuth(server, agent_name=name)
    if replace:
        auth.register(replace=True)
    return auth.login(read_code=read_code)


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
