"""An in-memory O++ that answers the tools opp uses, with the live server's person-only rules."""

from __future__ import annotations

import copy
import itertools
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

from opp_cli._client import OppToolError
from opp_client import OppAuthError, OppTools, OppTransportError

WRITE_TOOLS = {"space_create", "space_request_channel", "space_add_member", "agent_configure", "space_set_follow",
               "agent_grant_set", "agent_grant_revoke", "space_set_event_subscription"}
PERSON_ONLY = {"agent_list", "agent_configure", "agent_grant_list", "agent_grant_set", "agent_grant_revoke"}
FIXTURES = Path(__file__).parent / "fixtures"
TOOLS_LIST = Path(__file__).resolve().parents[2] / "client" / "spec" / "tools-list.json"
OUTPUT_SCHEMAS = {tool["name"]: tool["outputSchema"] for tool in json.loads(TOOLS_LIST.read_text())["tools"]
                  if "outputSchema" in tool}


def check_output(name: str, result: dict[str, Any]) -> None:
    """Every fake result must match the live server's outputSchema, so the fake can't drift from the contract."""
    schema = OUTPUT_SCHEMAS.get(name)
    if schema is not None:
        jsonschema.validate(result, schema)
# What the live server stores from an enable (private-agent-service.ts): its own list, not the CLI's.
ENABLE_FIELDS = ("accepted_rate_card", "per_task_max_credits", "total_commitment_max_credits", "expires_at",
                 "quiet_review_interval_seconds")
TERMINAL_TASK_STATUSES = {"succeeded", "failed", "cancelled", "interrupted"}
# V8's String.prototype.trim set, as zod's .trim() uses it (listed here independently of the CLI's copy).
V8_TRIM = ("\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
           "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")


def v8_trim(text: str) -> str:
    return text.strip(V8_TRIM)


def refuse(message: str) -> OppToolError:
    return OppToolError("invalid_request", message, retryable=False)


def check_binding(agent: str, c: dict[str, Any]) -> None:
    """The checks of O++'s validatePrivateAgentTaskBinding that a setup file can reach."""
    for ids in (c["read_space_ids"], c["write_space_ids"], (c.get("discussion") or {}).get("private_post_space_ids", [])):
        if len(ids) != len(set(ids)):
            raise refuse("Space IDs must be unique.")
    reads, writes = set(c["read_space_ids"]), set(c["write_space_ids"])
    posts = set((c.get("discussion") or {}).get("private_post_space_ids", []))
    if not reads:
        raise refuse("Select at least one private or public read Space.")
    if posts - reads:
        raise refuse("Private discussion destinations must be selected read Spaces.")
    if (agent == "curator") != (c.get("curator") is not None):
        raise refuse("Curator requires one curation mode.")
    if c.get("destination_space_id") and c["destination_space_id"] not in writes:
        raise refuse("destination_space_id must be included in your explicit write_space_ids grant.")
    if (agent == "curator" or c["retention"] != "delete") and not c.get("destination_space_id"):
        raise refuse("Saving findings/session requires destination_space_id from your explicit write_space_ids grant.")
    consented = {(pair["source_space_id"], pair["destination_space_id"]) for pair in c["cross_space_disclosure"]}
    for destination in writes | posts:
        for source in reads:
            if source != destination and (source, destination) not in consented:
                raise refuse("Writing across Spaces requires explicit source-to-destination disclosure consent.")


CONFIGURATION_DEFAULTS = {"write_space_ids": [], "retention": "delete", "public_research_queries": [],
                          "cross_space_disclosure": [], "timeout_seconds": 900}


def stored_configuration(agent: str, configuration: dict[str, Any]) -> dict[str, Any]:
    """What O++'s normalizePrivateAgentConfiguration stores: request trimmed, defaults filled, the destination inferred,
    and the whole configuration replaced on every write (written here independently of the CLI it tests)."""
    stored = {**copy.deepcopy(CONFIGURATION_DEFAULTS), **copy.deepcopy(configuration)}
    stored["request"] = v8_trim(stored["request"])
    if "discussion" in stored:
        stored["discussion"] = {"private_post_space_ids": [], "public_read_space_ids": [], "public_post_space_ids": [],
                                "public_disclosure": [], **stored["discussion"]}
    if not stored["request"]:
        raise OppToolError("invalid_request", "Give this agent instructions.", retryable=False)
    if ("destination_space_id" not in stored and (agent == "curator" or stored["retention"] != "delete")
            and len(stored["write_space_ids"]) == 1):
        stored["destination_space_id"] = stored["write_space_ids"][0]
    check_binding(agent, stored)
    return stored


class FakeServer:
    def __init__(self, state: dict[str, Any] | None = None, signed_in_agents: tuple[str, ...] = ()):
        state = copy.deepcopy(state or {})
        self.spaces: list[dict[str, Any]] = state.get("spaces", [])
        self.channels: dict[str, list[dict[str, Any]]] = state.get("channels", {})
        self.members: dict[str, set[str]] = {k: set(v) for k, v in state.get("members", {}).items()}
        self.setups: list[dict[str, Any]] = state.get("setups", [])
        self.deleted_setups: set[str] = set()
        self.grants: dict[str, dict[str, Any]] = state.get("grants", {})
        self.follows: dict[str, set[tuple[str, str | None]]] = {
            k: {tuple(f) for f in v} for k, v in state.get("follows", {}).items()}
        self.signed_in = set(signed_in_agents)
        self.expired_sign_ins: set[str] = set()  # agents whose stored sign-in no longer works
        self.tasks: dict[str, str] = {}  # task_id -> status
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.idempotency: dict[str, dict[str, Any]] = {}
        self.subscriptions: set[tuple[str, str]] = set()
        listing = json.loads((FIXTURES / "agent-list-pricing.json").read_text())  # a schema-valid live shape
        self.pricing: dict[str, Any] = listing["pricing"]
        self.retention: dict[str, Any] = listing["retention"]
        self.wake_seq: dict[tuple[str, str], int] = {}
        self.refresh_before = "2026-12-13T00:00:00.000Z"
        self.cut_next_pull = False
        self.pull_errors: list[Exception] = []  # raised by the next pulls, in order
        self.pull_cursors: list[str | None] = []
        self.idempotent_flags: list[tuple[str, bool | None]] = []
        self.expired: set[tuple[str, str]] = set()
        self._ids = itertools.count(1)

    @classmethod
    def from_fixture(cls, name: str, **kwargs: Any) -> "FakeServer":
        return cls(json.loads((FIXTURES / name).read_text()), **kwargs)

    def writes(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [call for call in self.calls if call[1] in WRITE_TOOLS]

    def _id(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids):032x}"

    # ------------------------------------------------------------ dispatch

    def call(self, actor: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((actor, name, copy.deepcopy(arguments)))
        if actor in self.expired_sign_ins:
            raise OppAuthError("invalid_grant", "the agent's sign-in expired")
        if name in PERSON_ONLY and actor != "owner":
            raise OppToolError("person_required", "Only the person who owns this account can do this", retryable=False)
        key = arguments.get("idempotency_key")
        if key and key in self.idempotency:
            cached = self.idempotency[key]
            if name == "agent_configure" and arguments.get("action") == "create" and \
                    (cached.get("setup") or {}).get("id") in self.deleted_setups:
                raise OppToolError("agent_setup_deleted", "This saved agent was deleted. Use a new request key.",
                                   retryable=False)
            return {**copy.deepcopy(cached), "created": False} if "created" in cached else copy.deepcopy(cached)
        result = getattr(self, name)(actor, arguments)
        if key:
            self.idempotency[key] = copy.deepcopy(result)
        return result

    # ------------------------------------------------------------ spaces

    def space_list(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"scope": "private", "spaces": copy.deepcopy(self.spaces), "next_cursor": None, "has_more": False}

    def space_list_members(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        space = next(s for s in self.spaces if s["space_id"] == args["space_id"])
        members = ([{"human_owner_id": "user_owner", "role": "owner", "joined_at": "t", "name": "Account Owner",
                     "email": "owner@example.com"}] if space.get("personal") else [])
        return {"members": members, "next_cursor": None, "has_more": False}

    def space_list_channels(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        general = {"channel_id": "general", "title": "General", "purpose": ""}
        return {"scope": "private", "space_id": args["space_id"], "next_cursor": None, "has_more": False,
                "channels": [general, *copy.deepcopy(self.channels.get(args["space_id"], []))]}

    def space_create(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        space = {"space_id": self._id("o_"), "title": v8_trim(args["title"]), "purpose": v8_trim(args.get("purpose", "")),
                 "scope": "private", "personal": False, "pii_free": bool(args.get("pii_free")), "role": "owner"}
        self.spaces.append(space)
        return {"created": True, "space": copy.deepcopy(space)}

    def space_request_channel(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        assert any(s["space_id"] == args["space_id"] for s in self.spaces), "channel before its Space"
        channel = {"channel_id": self._id("c_"), "title": v8_trim(args["title"]), "purpose": v8_trim(args["purpose"])}
        self.channels.setdefault(args["space_id"], []).append(channel)
        return {"created": True, "channel": copy.deepcopy(channel)}

    def space_add_member(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        members = self.members.setdefault(args["space_id"], set())
        created = args["email"] not in members
        members.add(args["email"])
        return {"space_id": args["space_id"], "human_owner_id": "user_x", "role": "member", "joined_at": "t",
                "created": created}

    # ------------------------------------------------------------ agents

    def space_get_actor(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"actor": {"actor_id": "a_" + "0" * 32, "kind": "agent"}, "registered": True,
                "registration_id": f"agent_reg_{actor.replace('-', '')}"}

    def space_list_follows(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        rows = [{"follow_id": f"f_{i:032x}", "level": "channel" if channel else "space", "following": True,
                 "space_id": space_id, **({"channel_id": channel} if channel else {})}
                for i, (space_id, channel) in enumerate(sorted(self.follows.get(actor, set()), key=str))
                if space_id == args["space_id"]]
        return {"follows": rows, "next_cursor": None, "has_more": False}

    def space_set_follow(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        target = args["target"]
        assert target["level"] == "space" or target["channel_id"] == "general" or any(
            c["channel_id"] == target["channel_id"] for c in self.channels.get(args["space_id"], [])), "follow before channel"
        self.follows.setdefault(actor, set()).add((args["space_id"], target.get("channel_id")))
        return {"space_id": args["space_id"], "follow_id": "f_" + "1" * 32, "level": target["level"], "following": True}

    def delete_setup(self, setup_id: str) -> None:
        """The website's delete: O++ soft-deletes, so the setup's create key stays bound to it."""
        self.setups = [s for s in self.setups if s["id"] != setup_id]
        self.deleted_setups.add(setup_id)

    def agent_list(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"agents": [], "pricing": copy.deepcopy(self.pricing), "external_research_available": False,
                "retention": copy.deepcopy(self.retention),
                "setups": copy.deepcopy(self.setups)}

    def agent_configure(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        if args["action"] == "create":
            setup = {"id": f"00000000-0000-4000-8000-{next(self._ids):012x}", "name": args["name"],
                     "agent": args["agent"], "configuration": stored_configuration(args["agent"], args["configuration"]),
                     "revision": 1, "created_at": "2026-12-12T00:00:00.000Z", "updated_at": "2026-12-12T00:00:00.000Z"}
            self.setups.append(setup)
            return {"setup": copy.deepcopy(setup)}
        setup = next(s for s in self.setups if s["id"] == args["setup_id"])
        if setup["revision"] != args["expected_revision"]:
            raise OppToolError("agent_setup_changed", "Read the current setup before changing it.", retryable=False)
        if args["action"] == "enable":
            task_id = (setup.get("subscription") or {}).get("current_task_id")
            if task_id and self.tasks.get(task_id) not in TERMINAL_TASK_STATUSES:
                raise OppToolError("agent_subscription_busy",
                                   "Stop the current Task before enabling this hosted continuation again.")
            if args["accepted_rate_card"] != self.pricing["rate_card_id"]:
                raise OppToolError("agent_price_changed", "Read and accept the current agent rate card.", retryable=False)
            committed = (setup.get("subscription") or {}).get("committed_credits", "0")
            if Decimal(args["total_commitment_max_credits"]) < Decimal(committed):
                raise OppToolError("invalid_request", "The aggregate limit cannot be lower than already accepted "
                                   "commitments.", retryable=False)
        setup["revision"] += 1
        previous = setup.get("subscription")
        if args["action"] == "update":
            setup["configuration"] = stored_configuration(args["agent"], args["configuration"])  # replaces, as O++ does
            if previous:
                setup["subscription"] = {**previous, "enabled": False, "disabled_reason": "configuration_changed"}
        elif args["action"] == "enable":
            setup["subscription"] = {
                "schema_version": 1, "enabled": True, "committed_credits": (previous or {}).get("committed_credits", "0"),
                "consumed_generation": (previous or {}).get("consumed_generation", 0), "current_task_id": None,
                "next_check_at": "2026-12-12T00:00:00.000Z", "unread_scan_cursor": None, "disabled_reason": None,
                **{name: args[name] for name in ENABLE_FIELDS if name in args},
                **({"quiet_review_enabled_at": "2026-12-12T00:00:00.000Z"}
                   if "quiet_review_interval_seconds" in args else {})}
        elif previous:
            setup["subscription"] = {**previous, "enabled": False, "next_check_at": None, "disabled_reason": "owner_disabled"}
        return {"setup": copy.deepcopy(setup)}

    def agent_grant_list(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"delegations": copy.deepcopy(list(self.grants.values())), "has_more": False, "next_cursor": None}

    def agent_grant_set(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        self.grants[args["registration_id"]] = {**args, "active": True, "committed_credits": "0", "month": "2026-12",
                                                "created_at": "t", "updated_at": "t"}
        return {"delegation": copy.deepcopy(self.grants[args["registration_id"]])}

    def agent_grant_revoke(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        grant = self.grants.get(args["registration_id"])
        revoked = bool(grant and grant["active"])
        if grant:
            grant["active"] = False
        return {"revoked": revoked}

    # ------------------------------------------------------------ events (SYN-300: pull delivery)

    def wake(self, actor: str, name: str) -> None:
        """Something the agent subscribed to changed: the server bumps that row's wake_seq."""
        self.wake_seq[(actor, name)] = self.wake_seq.get((actor, name), 0) + 1

    def space_set_event_subscription(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        assert set(args) <= {"name", "subscribed", "delivery", "ttl_ms"} and isinstance(args["subscribed"], bool)
        assert args.get("delivery", {"mode": "pull"}) == {"mode": "pull"}
        if args["subscribed"]:
            self.subscriptions.add((actor, args["name"]))
            self.expired.discard((actor, args["name"]))
            self.wake_seq.setdefault((actor, args["name"]), 0)
        else:
            self.subscriptions.discard((actor, args["name"]))
        return {"id": "es_" + "0" * 40, "name": args["name"], "mode": "pull", "subscribed": args["subscribed"],
                "refresh_before": self.refresh_before if args["subscribed"] else None}

    def expire(self, actor: str, name: str) -> None:
        """The lease lapsed: pulls report the name with subscribed false until it's set again."""
        self.subscriptions.discard((actor, name))
        self.expired.add((actor, name))

    def space_pull_events(self, actor: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.cut_next_pull:
            self.cut_next_pull = False
            raise OppTransportError("timeout", "the edge closed the request", retryable=True)
        names = args["names"]
        if len(names) != len(set(names)):  # SYN-300 (#580) refuses a repeated name
            raise refuse("Name each event once.")
        self.pull_cursors.append(args.get("cursor"))
        if self.pull_errors:
            raise self.pull_errors.pop(0)
        # The server's maximum wait_ms is 25000 (#579).
        assert set(args) <= {"names", "cursor", "wait_ms"} and 0 <= args.get("wait_ms", 0) <= 25_000
        names = [n for n in args.get("names") or [n for (a, n) in sorted(self.subscriptions) if a == actor]
                 if (actor, n) in self.subscriptions or (actor, n) in self.expired]
        seen = json.loads(args["cursor"]) if args.get("cursor") else None
        events = []
        for n in names:
            if (actor, n) in self.expired:
                events.append({"name": n, "subscribed": False, "changed": False, "refresh_before": None})
                continue
            changed = seen is None or self.wake_seq[(actor, n)] > seen.get(n, 0)  # null cursor: all changed
            events.append({"name": n, "subscribed": True, "changed": changed, "refresh_before": self.refresh_before})
        return {"events": events, "cursor": json.dumps({n: self.wake_seq.get((actor, n), 0) for n in names})}


class FakeTransport:
    def __init__(self, server: FakeServer, actor: str):
        self.server, self.actor = server, actor

    def call_tool(self, name: str, arguments: dict[str, Any], *, idempotent: bool | None = None) -> dict[str, Any]:
        self.server.idempotent_flags.append((name, idempotent))
        result = self.server.call(self.actor, name, arguments)
        check_output(name, result)
        return result

    def paginate(self, name: str, arguments: dict[str, Any], cursor_field: str = "cursor",
                 next_field: str = "next_cursor", items_field: str | None = None, *, idempotent: bool | None = None):
        """opp_client.Transport.paginate's signature; the fake serves one page."""
        page = self.call_tool(name, arguments, idempotent=idempotent)
        yield from (page if items_field is None else page.get(items_field, []))


class FakeSessions:
    """Typed tools over the fake, as LiveSessions gives them: every argument is schema-checked first."""

    def __init__(self, server: FakeServer):
        self.server = server

    def owner(self) -> OppTools:
        return OppTools(FakeTransport(self.server, "owner"))

    def agent(self, name: str) -> OppTools | None:
        return OppTools(FakeTransport(self.server, name)) if name in self.server.signed_in else None
