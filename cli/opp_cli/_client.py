"""The one place the CLI touches the O++ Python client (opp_client, SYN-301/302).

Plan, apply and approve make every call through the generated `OppTools`, so
arguments are checked against each tool's input schema before anything is
sent. The stdio proxy forwards raw JSON-RPC through `Transport.request`, and
the event runner calls the Events tools by name (below). If the client's names
change, only this file changes.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping

from opp_client import (PROTOCOL_VERSION, AgentCredentialAuth, CredentialStore, DeviceCodeAuth, InputValidationError,
                        OppAuthError, OppError, OppToolError, OppTools, ToolTransport, Transport)

from . import __version__

__all__ = ["PROTOCOL_VERSION", "InputValidationError", "OppAuthError", "OppError", "OppToolError", "OppTools", "ToolTransport", "Transport", "agent_transport",
           "call_tool_raw", "check_arguments", "claim_will_start", "clear_leftovers", "list_tools", "agent_status", "login_agent", "login_owner", "owner_transport", "server_host"]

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


def claim_will_start(server: str, name: str, *, replace: bool) -> bool:
    """Whether `opp agent login` (with --replace or not) starts a claim, so needs the person's email and a terminal;
    read from disk only. A --replace whose new registration is already claimed only revokes and swaps, so it
    starts none. The client checks the hint itself too: a pending file another run changes meanwhile is safe."""
    auth = AgentCredentialAuth(server, agent_name=name)
    if replace and auth.has_credential():
        try:
            record = _pending(auth, _registration_id(auth.store.read())).store.read()
        except (OppError, ValueError):  # damaged: --replace deletes it (_read_side) and a new claim starts
            return True
        if not isinstance(record, Mapping) or not isinstance(record.get("registration"), Mapping):
            return True  # none (a claim starts), or not a record (_read_side deletes it, then one starts)
        return not record.get("claimed")
    return not auth.status()["claimed"]


# A registration that already existed and can never be claimed now (an expired, refused or used claim token).
_CLAIM_GONE_CODES = frozenset({"invalid_claim_token", "claim_expired", "not_claimable", "access_denied"})
# Side files an older opp left beside the credential: #16 (2e6544fa) wrote both, #17 (fc695d76) the retired copy.
_LEFTOVER_LABELS = ("retired", "replacing")


def login_agent(server: str, name: str, *, login_hint: str | None, replace: bool = False,
                read_code: Callable[[str], str] | None = None) -> dict[str, Any]:
    """Register the agent if needed and have its person claim it; returns the client's status. With replace, a
    saved registration is swapped for a new one once that one is claimed and a revoke of the old one has an
    answer that isn't a transient failure (_replace).
    login_hint is the claiming person's email; read_code reads the code from the claim page. Call clear_leftovers
    first."""
    auth = AgentCredentialAuth(server, agent_name=name)
    if not replace:
        return _login(auth, login_hint, read_code)
    with _replace_lock(auth):  # every --replace, a lost credential's too: one run per agent
        if auth.has_credential():
            return _replace(auth, login_hint, read_code)
        return _login(auth, login_hint, read_code)


def _login(auth: AgentCredentialAuth, login_hint: str | None,
           read_code: Callable[[str], str] | None) -> dict[str, Any]:
    existed = auth.has_credential()
    try:
        return auth.login(login_hint=login_hint, read_code=read_code)
    except OppError as error:
        if error.code not in _CLAIM_GONE_CODES:
            raise
        if auth.status()["claimed"]:  # another run claimed or swapped in a registration meanwhile: nothing to redo
            return auth.status()
        if not existed:
            raise
        raise OppAuthError(error.code, f"{error.message} The saved registration can't be claimed; start over with "
                           f"`opp agent login {auth.agent_name} --replace --login-hint <email>`.") from error


def clear_leftovers(server: str, name: str) -> list[dict[str, Any]]:
    """For each side file an older opp left beside the credential: a copy of the working registration is deleted;
    any other registration is revoked and its copy deleted, unless the revoke didn't finish (network, 408, 429,
    5xx), when the copy is kept and the next agent login tries again. Returns {registration_id, error, kept} for
    each one a revoke was tried for (error None: the provider accepted it)."""
    auth = AgentCredentialAuth(server, agent_name=name)
    tried = []
    for label in _LEFTOVER_LABELS:
        side = _side(auth, label)
        if side.store.path.exists():
            with auth.store.locked():  # one run revokes it: another finds it gone
                outcome = _clear_leftover(auth, side)
            if outcome is not None:
                tried.append(outcome)
    return tried


def _clear_leftover(auth: AgentCredentialAuth, side: AgentCredentialAuth) -> dict[str, Any] | None:
    working = _registration_id(auth.store.read())
    record, outcome = _read_side(side), None
    if record is not None and _registration_id(record) != working:
        outcome = {"registration_id": _registration_id(record), "error": None, "kept": False}
        try:
            AgentCredentialAuth.revoke_registration(record)
        except OppError as error:
            outcome.update(error=error.code, kept=error.retryable)
            if error.retryable:  # the only copy opp has to revoke it with: the next agent login tries again
                return outcome
    side.store.path.unlink(missing_ok=True)
    return outcome


def _read_side(side: AgentCredentialAuth) -> Any:
    """The one reader of side files (leftovers, stale and resumed pending registrations): the record, or None when
    there is none. A damaged file (empty, not JSON, not UTF-8, or JSON that isn't a record with a registration
    object) can be neither revoked from nor resumed, so it is deleted, and side_file_damaged names it; each run
    names and deletes one, and a run with none left starts clean (as #17 did for a pending file)."""
    cause: Exception | None = None
    try:
        record = side.store.read()
    except (OppError, ValueError) as error:
        if isinstance(error, OppError) and error.code != "credentials_corrupt":  # e.g. an unsafe directory: not damage
            raise
        cause, detail = error, error.code if isinstance(error, OppError) else type(error).__name__
    else:
        if record is None or (isinstance(record, Mapping) and isinstance(record.get("registration"), Mapping)):
            return record
        detail = "not a registration record"
    side.store.path.unlink(missing_ok=True)
    raise OppAuthError("side_file_damaged", f"{side.store.path} was damaged ({detail}), so opp deleted it. Nothing "
                       "in it could be revoked or resumed: a registration it held keeps any grant until the account "
                       f"owner revokes it. Run `opp agent login {side.agent_name} --login-hint <email>` (with --replace if you used "
                       "it) again.") from cause


def _registration_id(record: Any) -> Any:
    registration = record.get("registration") if isinstance(record, Mapping) else None
    return registration.get("id") if isinstance(registration, Mapping) else None


@contextmanager
def _replace_lock(auth: AgentCredentialAuth) -> Iterator[None]:
    """One --replace per agent at a time, for the whole run, claim prompt included. A lock file of its own, so the
    running agent's token() never waits on it; the OS releases it when the run exits, crashes or is interrupted."""
    import fcntl
    auth.store._ensure_dir()  # the client's checked 0700 directory: a lost credential's --replace saved nothing yet
    fd = os.open(auth.store.path.with_name(f".{auth.store.path.name}.replace.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OppAuthError("replace_in_progress", f"another `opp agent login {auth.agent_name} --replace` is "
                               "running; finish it or press Ctrl-C there.") from None
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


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


def _discard(side: AgentCredentialAuth) -> None:
    """Best effort: revoke a side file's registration, then delete the file. Only --replace touches side files,
    and it holds the replace lock."""
    record = _read_side(side)
    try:
        AgentCredentialAuth.revoke_registration(record)
    except Exception:  # noqa: BLE001 - never claimed or never swapped in; deleting it is what matters (not Ctrl-C)
        pass
    side.store.path.unlink(missing_ok=True)


def _replace(auth: AgentCredentialAuth, login_hint: str | None,
             read_code: Callable[[str], str] | None) -> dict[str, Any]:
    """Claim a new registration in a side file while the working credential stays in place. Then, under the
    credential's lock, revoke the old registration and move the new one over it in one rename. A revoke that may
    yet succeed (network, 408, 429, 5xx, Ctrl-C) swaps nothing and keeps the claimed side file, so --replace again
    resumes and retries; any other answer still swaps, and the result names it. Runs under _replace_lock."""
    pending = _pending(auth, _registration_id(auth.store.read()))
    for stale in auth.store.path.parent.glob(f".{auth.store.path.stem}.replacing-*.json"):
        if stale != pending.store.path:  # left for a registration that is no longer the working one
            _discard(_side(auth, stale.stem.split(".", 2)[2]))
    _read_side(pending)  # a damaged one is deleted and named before it is resumed
    try:
        pending.login(login_hint=login_hint, read_code=read_code)
    except OppError as error:
        if error.code not in _CLAIM_GONE_CODES:
            raise
        _discard(pending)
        raise OppAuthError(error.code, f"{error.message} The new registration waiting to be claimed can't be "
                           "claimed, so opp discarded it; start a new one with "
                           f"`opp agent login {auth.agent_name} --replace --login-hint <email>`.") from error
    revoke_error = None
    with auth.store.locked():
        old = auth.store.read()  # under the lock: the refresh token the running agent holds now
        if old is not None:
            try:
                AgentCredentialAuth.revoke_registration(old)
            except OppError as error:
                if error.retryable:
                    raise _revoke_unfinished(auth, old, error.code) from error
                revoke_error = error.code
            except KeyboardInterrupt as error:
                raise _revoke_unfinished(auth, old, "interrupted") from error
        os.replace(pending.store.path, auth.store.path)
    return {**auth.status(), "swapped": True, "old_saved": old is not None,
            "old_registration_id": _registration_id(old), "revoke_error": revoke_error}


def _revoke_unfinished(auth: AgentCredentialAuth, old: Any, code: str) -> OppAuthError:
    """The request may have reached the provider before it failed, so the working credential may be dead."""
    return OppAuthError(code, f"The revoke of the old registration {_registration_id(old)} didn't finish ({code}), "
                        "so it may already be revoked. Nothing was swapped; the new registration is claimed and kept. "
                        f"Run `opp agent login {auth.agent_name} --replace` again now to finish.")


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
