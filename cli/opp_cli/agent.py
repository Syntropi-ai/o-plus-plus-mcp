"""`opp agent mcp <name>` (stdio proxy acting as that agent) and `opp agent run --on-event`."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, TextIO

from . import __version__
from .display import plain
from ._client import (EVENTS_PULL_WAIT_MS, PROTOCOL_VERSION, OppError, OppTools, ToolTransport,
                      Transport, call_tool_raw, jsonrpc_error, list_tools, server_host,
                      server_instructions)

RENEW_MARGIN_SECONDS = 300


# ---------------------------------------------------------------- stdio proxy


def serve_stdio(name: str, transport: Transport, stdin: Iterable[str] = sys.stdin, stdout: TextIO = sys.stdout,
                list_tools_fn: Callable[[Any], list[dict[str, Any]]] = list_tools,
                call_raw_fn: Callable[[Any, str, dict[str, Any]], dict[str, Any]] = call_tool_raw) -> None:
    """A local MCP server on stdio whose every tool call is made upstream as the named agent.

    It speaks the one protocol version the upstream client speaks, forwards
    tool results (isError included) unchanged, and forwards upstream JSON-RPC
    errors as JSON-RPC errors with their code and data.
    """
    tools: list[dict[str, Any]] | None = None

    def reply(message_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        message = {"jsonrpc": "2.0", "id": message_id, **({"error": error} if error else {"result": result})}
        stdout.write(json.dumps(message) + "\n")
        stdout.flush()

    for line in stdin:
        if not line.strip():
            continue
        message_id = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                reply(None, error={"code": -32600, "message": "Invalid Request: expected a JSON object"})
                continue
            method, message_id, params = message.get("method"), message.get("id"), message.get("params") or {}
            if message_id is None:
                continue  # notifications (initialized, cancelled) need no answer
            if method == "initialize":
                if tools is None:
                    tools = list_tools_fn(transport)  # opens the upstream session as this agent
                result = {"protocolVersion": PROTOCOL_VERSION,
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": f"opp-agent-{name}", "version": __version__}}
                instructions = server_instructions(transport)
                if instructions:
                    result["instructions"] = instructions
                reply(message_id, result)
            elif method == "ping":
                reply(message_id, {})
            elif method == "tools/list":
                if tools is None:
                    tools = list_tools_fn(transport)
                reply(message_id, {"tools": tools})
            elif method == "tools/call":
                reply(message_id, call_raw_fn(transport, params["name"], params.get("arguments") or {}))
            else:
                reply(message_id, error={"code": -32601, "message": f"Method not found: {method}"})
        except json.JSONDecodeError:
            reply(None, error={"code": -32700, "message": "Parse error"})
        except OppError as error:
            reply(message_id, error=jsonrpc_error(error))
        except (KeyError, TypeError, AttributeError) as error:
            reply(message_id, error={"code": -32602, "message": f"Invalid params: {error}"})


# ---------------------------------------------------------------- run --on-event


# Not marked retryable, but one datastore blip during the read-only pull is worth pulling again for.
TRANSIENT_CODES = frozenset({"internal_error"})


def state_dir(server: str, name: str) -> Path:
    """Per server host and agent, like the client's credential store, so one server's cursor never reaches another."""
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "opp" / server_host(server) / "agents" / name


class CursorBusy(Exception):
    """Another runner holds this agent's cursor for the same event set."""


def lock_cursor(path: Path) -> TextIO:
    """Hold an exclusive lock on this cursor for the life of the runner: two runners sharing one cursor would each
    save over the other and hide wakes. Keep the returned file open; closing it (or exiting) releases the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(path.with_name(path.name + ".lock"), "a", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise CursorBusy(f"another opp agent run already uses this agent's cursor for these events ({path})") from None
    return lock


def cursor_path(server: str, name: str, events: Iterable[str]) -> Path:
    """One cursor per event set: a cursor holds only the events it pulled, so runners with different --event sets
    must never share one (each would invalidate the other's and fire handlers on wakes that never happened)."""
    key = hashlib.sha256("\n".join(sorted(set(events))).encode("utf-8")).hexdigest()[:16]
    return state_dir(server, name) / f"events-cursor-{key}"


class CommandFailed(Exception):
    """A command for this page failed; the cursor was kept so the page is pulled again."""

    def __init__(self, names: list[str]):
        super().__init__(f"command failed for {', '.join(map(plain, names))}")
        self.names = names


def _parse_time(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


class EventRunner:
    """Wakes on O++ Events (SYN-300 pull delivery) and runs a command for each changed event name.

    Wakes carry names and changed flags, never content, so the command gets
    `{name, changed, subscribed, refresh_before, agent, catch_up}` on stdin and
    reads state itself with the O++ tools. The first pull (no saved cursor) returns at
    once; the command then runs once per name with catch_up true so it reads
    the current state. Delivery is at least once: the cursor is saved only
    after every command for a page has succeeded. If one fails, the cursor is
    kept and the page is pulled again after a backoff (skip_failed saves it
    anyway). A pull cut by the edge is retried with the same cursor. Subscriptions are leases, renewed before
    refresh_before; an event pulled with subscribed false is set again and
    handled as a catch-up.
    """

    def __init__(self, name: str, transport: ToolTransport, command: str, events: list[str], cursor_path: Path,
                 out: TextIO | None = None, run: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.time, stop_on_error: bool = False, skip_failed: bool = False,
                 sleep: Callable[[float], None] = time.sleep):
        # O++ refuses a repeated name in one pull, so each is kept once, in order.
        self.name, self.transport, self.command, self.events = name, transport, command, list(dict.fromkeys(events))
        self.tools = OppTools(transport)
        self.cursor_path, self.out, self.run, self.clock, self.sleep = cursor_path, out or sys.stderr, run, clock, sleep
        self.stop_on_error, self.skip_failed = stop_on_error, skip_failed
        self.renew_at: dict[str, float] = {}

    def _log(self, text: str) -> None:
        stamp = datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"{stamp} opp agent run {plain(self.name)}: {plain(text)}", file=self.out, flush=True)

    def _schedule_renewal(self, event: str, refresh_before: str | None) -> None:
        refresh = _parse_time(refresh_before)
        self.renew_at[event] = (refresh - RENEW_MARGIN_SECONDS) if refresh else self.clock() + 3600

    def subscribe_due(self) -> None:
        now = self.clock()
        for event in self.events:
            if self.renew_at.get(event, 0) > now:
                continue
            result = self.tools.space_set_event_subscription(name=event, subscribed=True,  # type: ignore[arg-type]
                                                             delivery={"mode": "pull"})
            self._schedule_renewal(event, result.get("refresh_before"))
            self._log(f"subscribed to {event}")

    def _cursor(self) -> str | None:
        return self.cursor_path.read_text(encoding="utf-8").strip() or None if self.cursor_path.exists() else None

    def _save_cursor(self, cursor: str | None) -> None:
        if cursor is None:
            return
        self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=self.cursor_path.parent, prefix=self.cursor_path.name + ".")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(cursor)
        os.replace(temporary, self.cursor_path)

    def _handle(self, event: Mapping[str, object], catch_up: bool) -> bool:
        wake = {**event, "agent": self.name, "catch_up": catch_up}
        environment = {**os.environ, "OPP_AGENT": self.name, "OPP_EVENT_NAME": str(event.get("name", ""))}
        completed = self.run(self.command, shell=True, input=json.dumps(wake).encode("utf-8"), env=environment)
        self._log(f"{event.get('name', 'event')}{' (catch-up)' if catch_up else ''} -> exit {completed.returncode}")
        if completed.returncode != 0 and self.stop_on_error:
            raise SystemExit(completed.returncode)
        return completed.returncode == 0

    def poll_once(self) -> int:
        """One pull; returns how many times the command ran.

        Raises CommandFailed (cursor kept) when a command failed, unless skip_failed;
        SystemExit with the command's status under stop_on_error.
        """
        self.subscribe_due()
        cursor = self._cursor()
        # cursor null returns at once, reporting every active event as changed; then wait up to the maximum.
        page = self.tools.space_pull_events(names=self.events, cursor=cursor,  # type: ignore[arg-type]
                                            wait_ms=0 if cursor is None else EVENTS_PULL_WAIT_MS)
        catch_up = cursor is None
        handled, failed = 0, []
        for event in page.get("events", []):
            if not event.get("subscribed", True):
                # Expired or removed: set it again, then read, since a wake may have been missed meanwhile.
                self.renew_at.pop(event["name"], None)
                self.subscribe_due()
                wake_catch_up = True
            else:
                if event.get("refresh_before"):
                    self._schedule_renewal(event["name"], event["refresh_before"])
                if not (catch_up or event.get("changed")):
                    continue
                wake_catch_up = catch_up
            handled += 1
            if not self._handle(event, wake_catch_up):
                failed.append(str(event.get("name")))
        if failed and not self.skip_failed:
            raise CommandFailed(failed)
        self._save_cursor(page.get("cursor"))
        return handled

    def run_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                self.poll_once()
                backoff = 1.0
            except CommandFailed as failure:
                self._log(f"{failure}; cursor kept, pulling the same page again in {backoff:.0f}s")
            except OppError as error:  # an edge cut or a retryable failure: pull again with the same cursor
                if not error.retryable and error.code not in TRANSIENT_CODES:
                    raise
                if error.retry_after is not None:  # O++ said how long (rate_limited): wait exactly that
                    self._log(f"{error.code}; pulling again in {error.retry_after:g}s, as O++ asked")
                    self.sleep(error.retry_after)
                    continue
                self._log(f"{error.code}; pulling again in {backoff:.0f}s")
            else:
                continue
            self.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
