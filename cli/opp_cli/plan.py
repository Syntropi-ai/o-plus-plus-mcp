"""Read live state through the O++ tools and diff it against a setup file.

The server is the state: nothing is cached locally. Resources are matched by
stable names (Space and channel titles, setup names, agent sign-in names), and
server IDs found here or created by apply are kept only in memory (`Ids`).

Grant and spending changes are planned here too, but only `opp approve` sends
them: it builds this same plan as the owner, live, and shows each change's
`lines` (every term's live value and new value) before sending it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping, Protocol

from ._client import OppAuthError, OppTools
from .display import plain
from .setup_file import Setup

# Dependency order. Apply runs phases in this order; within a phase, file order.
SPACES, CHANNELS, MEMBERS, HOSTED, FOLLOWS, APPROVALS = range(1, 7)

# Ops that change something (plan exit code 2), ops that stop apply, and changes that can't be
# resolved until someone acts (they make plan, apply and approve exit non-zero).
CHANGE_OPS = {"create", "update", "follow", "approve"}
STOP_OPS = {"conflict"}
UNRESOLVED_OPS = {"blocked"}

Ids = dict[str, Any]


class Sessions(Protocol):
    """Typed tool access as the account owner, and as each signed-in linked agent."""

    def owner(self) -> OppTools: ...
    def agent(self, name: str) -> OppTools | None: ...


class OwnerOnly:
    """The owner's view: it never opens an agent credential, so every agent reads as not signed in."""

    def __init__(self, sessions: Sessions):
        self._sessions = sessions

    def owner(self) -> OppTools:
        return self._sessions.owner()

    def agent(self, name: str) -> OppTools | None:
        return None


@dataclass
class Action:
    phase: int
    key: str
    op: str
    summary: str
    actor: str = "owner"  # "owner" or a linked agent's name
    tool: str | None = None
    build: Callable[[Ids], dict[str, Any]] | None = None
    record: Callable[[Ids, dict[str, Any]], None] | None = None
    # live -> new lines: an update's changed fields, or an owner approval's heading then its terms
    lines: list[str] = field(default_factory=list)
    # For a create O++ may refuse because a setup made with its key was deleted: the same create with the key of
    # generation n (1, 2, ...). Deterministic, so overlapping applies send the same key and O++ replays one setup.
    rebuild_after_delete: Callable[[Ids, int], dict[str, Any]] | None = None
    waits_for_apply: bool = False  # an owner approval for a setup whose configuration apply hasn't sent yet
    # For an owner approval: True while the live state still equals what the owner was shown.
    recheck: Callable[[OppTools], bool] | None = None


@dataclass
class Plan:
    setup: Setup
    actions: list[Action] = field(default_factory=list)
    ids: Ids = field(default_factory=dict)

    def ordered(self) -> list[Action]:
        return sorted(self.actions, key=lambda action: action.phase)  # stable: keeps file order

    @property
    def changes(self) -> list[Action]:
        return [a for a in self.actions if a.op in CHANGE_OPS]

    @property
    def conflicts(self) -> list[Action]:
        return [a for a in self.actions if a.op in STOP_OPS]

    @property
    def blocked(self) -> list[Action]:
        return [a for a in self.actions if a.op in UNRESOLVED_OPS]

    @property
    def approvals(self) -> list[Action]:
        return [a for a in self.actions if a.op == "approve"]


def idempotency_key(setup: Setup, resource_key: str) -> str:
    """Stable per (setup file, resource): a retried apply replays the same write."""
    return "opp-apply-" + hashlib.sha256(f"{setup.digest}\n{resource_key}".encode()).hexdigest()[:40]


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def grant_matches(current: dict[str, Any] | None, per_task_max_credits: str,
                  monthly_commitment_max_credits: str) -> bool:
    """The one grant comparison: an active live grant with exactly these caps (as Credit amounts)."""
    if not current or not current.get("active"):
        return False
    return Decimal(current["per_task_max_credits"]) == Decimal(per_task_max_credits) \
        and Decimal(current["monthly_commitment_max_credits"]) == Decimal(monthly_commitment_max_credits)


# Every term agent_configure enable sets, with how the owner sees it. An absent term means "off".
CONTINUATION_TERMS = {"per_task_max_credits": "per-Task maximum", "total_commitment_max_credits": "total commitment ceiling",
                      "accepted_rate_card": "accepted rate card", "expires_at": "expires at",
                      "quiet_review_interval_seconds": "quiet review interval (s)"}


def _same_term(term: str, current: Any, wanted: Any) -> bool:
    if term.endswith("_credits") and current is not None and wanted is not None:
        return Decimal(current) == Decimal(wanted)
    return current == wanted


def continuation_matches(subscription: dict[str, Any] | None, terms: dict[str, Any]) -> bool:
    """The one continuation comparison: enabled live, with every term equal (absent on both sides counts as equal)."""
    live = subscription or {}
    return bool(live.get("enabled")) and all(
        _same_term(term, live.get(term), terms.get(term)) for term in CONTINUATION_TERMS)


def shown(value: Any) -> str:
    """A live or file value as the owner reads it: "off" when absent, otherwise repr so no text can forge a line."""
    return "off" if value is None else repr(value)


def change_line(label: str, current: Any, wanted: Any) -> str:
    return f"  {label + ':':<28}{shown(current)} -> {shown(wanted)}"


# ---------------------------------------------------------------- live state


@dataclass
class LiveState:
    spaces: dict[str, dict[str, Any]]  # setup key -> live space (matched by title)
    channels: dict[tuple[str, str], dict[str, Any]]  # (space key, channel key) -> live channel
    setups: dict[str, dict[str, Any]]  # hosted setup name -> live setup
    grants: dict[str, dict[str, Any]]  # registration_id -> delegation
    registrations: dict[str, str | None]  # agent name -> registration_id from its own sign-in (None: none usable)
    follows: dict[str, set[tuple[str, str | None]]]  # agent name -> {(space_id, channel_id|None)}
    pricing: dict[str, Any] = field(default_factory=dict)  # agent_list's live pricing, read when hosted setups exist


def _read_spaces(setup: Setup, tools: OppTools
                 ) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """The file's Spaces (by exact title) and channels as these tools see them: the owner's or an agent's own."""
    by_title: dict[str, list[dict[str, Any]]] = {}
    for space in tools.iter_space_list(scope="private"):
        if not space.get("personal"):
            by_title.setdefault(space["title"], []).append(dict(space))
    spaces: dict[str, dict[str, Any]] = {}
    for key, declared in setup.spaces.items():
        matches = by_title.get(declared["title"], [])
        if len(matches) > 1:
            raise SystemExit(f"spaces.{key}: {len(matches)} private Spaces are titled {declared['title']!r}; "
                             "rename the extras so the title identifies one Space")
        if matches:
            spaces[key] = matches[0]

    channels: dict[tuple[str, str], dict[str, Any]] = {}
    for key, space in spaces.items():
        live = {c["title"]: dict(c) for c in tools.iter_space_list_channels(space_id=space["space_id"])}
        for channel_key, declared in setup.spaces[key].get("channels", {}).items():
            if declared["title"] in live:
                channels[(key, channel_key)] = live[declared["title"]]
    return spaces, channels


def _read_agent(tools: OppTools, spaces: dict[str, dict[str, Any]], agent: dict[str, Any]
                ) -> tuple[str | None, set[tuple[str, str | None]] | None]:
    """An agent's registration and current follows, read with its own session; (None, None) if its sign-in failed."""
    try:
        registration = tools.space_get_actor().get("registration_id")
    except OppAuthError:  # an expired sign-in can't vouch for the registration; treated as none
        return None, None
    current: set[tuple[str, str | None]] = set()
    for space_id in {spaces[t["space"]]["space_id"] for t in agent.get("follows", []) if t["space"] in spaces}:
        for row in tools.iter_space_list_follows(space_id=space_id):
            if row.get("following") and row["level"] in ("space", "channel"):
                current.add((row["space_id"], row.get("channel_id") if row["level"] == "channel" else None))
    return registration, current


def read_state(setup: Setup, sessions: Sessions) -> LiveState:
    owner = sessions.owner()
    spaces, channels = _read_spaces(setup, owner)

    setups: dict[str, dict[str, Any]] = {}
    pricing: dict[str, Any] = {}
    if setup.hosted_agents:
        listing = owner.agent_list()
        by_name: dict[str, list[dict[str, Any]]] = {}
        for live_setup in listing.get("setups", []):
            by_name.setdefault(live_setup["name"], []).append(dict(live_setup))
        for name in setup.hosted_agents:
            if len(by_name.get(name, [])) > 1:
                raise SystemExit(f"hosted_agents[{name!r}]: {len(by_name[name])} hosted setups on O++ are named {name!r} "
                                 f"({', '.join(repr(s['id']) for s in by_name[name])}); delete or rename the extras so "
                                 "the name identifies one setup")
        setups = {name: copies[0] for name, copies in by_name.items()}
        pricing = dict(listing["pricing"])

    registrations: dict[str, str | None] = {}
    follows: dict[str, set[tuple[str, str | None]]] = {}
    for name, agent in setup.agents.items():
        tools = sessions.agent(name)
        registrations[name], current = _read_agent(tools, spaces, agent) if tools is not None else (None, None)
        if current is not None:
            follows[name] = current

    grants: dict[str, dict[str, Any]] = {}
    if any("grant" in agent for agent in setup.agents.values()):
        grants = {g["registration_id"]: dict(g) for g in owner.iter_agent_grant_list()}

    return LiveState(spaces, channels, setups, grants, registrations, follows, pricing)


# ---------------------------------------------------------------- diff


def build_plan(setup: Setup, sessions: Sessions) -> Plan:
    return diff(setup, read_state(setup, sessions))


def build_agent_plan(setup: Setup, sessions: Sessions, name: str) -> Plan:
    """An agent's own pass: only its follows, read and set with its own session. It never opens the owner's sign-in,
    so the owner's and the agent's credentials don't have to share a config directory."""
    agent = setup.agents.get(name)
    if agent is None:
        raise SystemExit(f"opp: the setup file has no agents.{plain(name)}")
    tools = sessions.agent(name)
    if tools is None:
        raise SystemExit(f"opp: agent {name!r} is not signed in here; run `opp agent login {plain(name)} "
                         "--login-hint <email>` as that agent")
    spaces, channels = _read_spaces(setup, tools)
    registration, current = _read_agent(tools, spaces, agent)
    if current is None:
        raise SystemExit(f"opp: agent {name!r}'s sign-in no longer works; its person runs "
                         f"`opp agent login {plain(name)} --replace --login-hint <email>` as that agent")
    live = LiveState(spaces, channels, {}, {}, {name: registration}, {name: current})
    plan = Plan(setup)
    _seed_ids(plan, live)
    if _registration_conflict(plan, name, registration, agent.get("registration_id")):
        return plan
    ready = []
    for target in agent.get("follows", []):
        channel = target.get("channel")
        missing = (target["space"] not in spaces or
                   (channel not in (None, "general") and (target["space"], channel) not in channels))
        if missing:
            where = f"{target['space']}/{channel}" if channel else target["space"]
            plan.actions.append(Action(FOLLOWS, f"follow:{name}:{where}", "blocked",
                                       f"agent {name!r} can't see {where} on O++ yet; the owner runs opp apply first"))
        else:
            ready.append(target)
    _diff_follows(plan, live, name, {**agent, "follows": ready})
    return plan


def _seed_ids(plan: Plan, live: LiveState) -> None:
    for key, space in live.spaces.items():
        plan.ids[f"space:{key}"] = space["space_id"]
    for (space_key, channel_key), channel in live.channels.items():
        plan.ids[f"channel:{space_key}:{channel_key}"] = channel["channel_id"]


def _registration_conflict(plan: Plan, name: str, signed_in_as: str | None, declared: str | None) -> bool:
    if signed_in_as is not None and declared is not None and signed_in_as != declared:
        plan.actions.append(Action(APPROVALS, f"agent:{name}", "conflict",
                                   f"agents.{name}.registration_id is {plain(declared)}, but agent {name!r} here is "
                                   f"signed in as {plain(signed_in_as)}; fix the setup file"))
        return True
    return False


def diff(setup: Setup, live: LiveState) -> Plan:
    plan = Plan(setup)
    _seed_ids(plan, live)
    _diff_spaces(plan, live)
    _diff_hosted(plan, live)
    _diff_agents(plan, live)
    return plan


def _diff_spaces(plan: Plan, live: LiveState) -> None:
    setup = plan.setup
    for key, declared in setup.spaces.items():
        pii_free = declared.get("pii_free", False)
        current = live.spaces.get(key)
        if current is None:
            def build(_ids: Ids, key=key, declared=declared, pii_free=pii_free) -> dict[str, Any]:
                args = {"title": declared["title"], "idempotency_key": idempotency_key(setup, f"space:{key}")}
                if "purpose" in declared:
                    args["purpose"] = declared["purpose"]
                if pii_free:
                    args["pii_free"] = True
                return args

            def record(ids: Ids, result: dict[str, Any], key=key) -> None:
                ids[f"space:{key}"] = result["space"]["space_id"]

            label = " (pii_free, permanent)" if pii_free else ""
            plan.actions.append(Action(SPACES, f"space:{key}", "create", f"create Space {declared['title']!r}{label}",
                                       tool="space_create", build=build, record=record))
        else:
            if bool(current.get("pii_free", False)) != pii_free:
                plan.actions.append(Action(SPACES, f"space:{key}", "conflict",
                                           f"Space {declared['title']!r} has pii_free={bool(current.get('pii_free'))}; "
                                           f"the file says {pii_free}. The label is permanent, so create a new Space "
                                           "with a new title instead"))
            if declared.get("purpose", "") != current.get("purpose", ""):
                plan.actions.append(Action(SPACES, f"space:{key}", "drift",
                                           f"Space {declared['title']!r} purpose differs; O++ has no tool to edit it"))

        for channel_key, channel in declared.get("channels", {}).items():
            if (key, channel_key) in live.channels:
                continue

            def build_channel(ids: Ids, key=key, channel_key=channel_key, channel=channel) -> dict[str, Any]:
                return {"space_id": ids[f"space:{key}"], "title": channel["title"], "purpose": channel["purpose"],
                        "idempotency_key": idempotency_key(setup, f"channel:{key}:{channel_key}")}

            def record_channel(ids: Ids, result: dict[str, Any], key=key, channel_key=channel_key) -> None:
                ids[f"channel:{key}:{channel_key}"] = result["channel"]["channel_id"]

            plan.actions.append(Action(CHANNELS, f"channel:{key}:{channel_key}", "create",
                                       f"create channel {channel['title']!r} in {declared['title']!r}",
                                       tool="space_request_channel", build=build_channel, record=record_channel))

        for member in declared.get("members", []):
            email = member["email"]
            plan.actions.append(Action(
                MEMBERS, f"member:{key}:{mask_email(email)}", "ensure",
                f"ensure member {mask_email(email)!r} in {declared['title']!r} (O++ lists members without emails, "
                "so apply re-sends this; the server reports created: false when nothing changes)",
                tool="space_add_member",
                build=lambda ids, key=key, email=email: {"space_id": ids[f"space:{key}"], "email": email}))


def hosted_configuration(declared: dict[str, Any], ids: Ids) -> dict[str, Any]:
    """The agent_configure configuration a hosted entry stands for, with Space keys resolved to IDs."""
    def space_ids(keys: list[str]) -> list[str]:
        return [ids.get(f"space:{k}", f"<new Space {k}>") for k in keys]

    configuration: dict[str, Any] = {"request": declared["request"], "read_space_ids": space_ids(declared["read_spaces"])}
    if "write_spaces" in declared:
        configuration["write_space_ids"] = space_ids(declared["write_spaces"])
    if "destination_space" in declared:
        configuration["destination_space_id"] = space_ids([declared["destination_space"]])[0]
    if "retention" in declared:
        configuration["retention"] = declared["retention"]
    if "timeout_seconds" in declared:
        configuration["timeout_seconds"] = declared["timeout_seconds"]
    if "post_spaces" in declared:
        configuration["discussion"] = {"private_post_space_ids": space_ids(declared["post_spaces"])}
    return configuration


def _stored_discussion(discussion: dict[str, Any] | None) -> dict[str, Any] | None:
    full = {"private_post_space_ids": [], "public_read_space_ids": [], "public_post_space_ids": [], "public_disclosure": [],
            **(discussion or {})}
    return full if any(full.values()) else None


def stored_configuration(configuration: dict[str, Any]) -> dict[str, Any]:
    """The whole configuration as O++ stores it (normalizePrivateAgentConfiguration): defaults filled, destination
    inferred. An update replaces the whole configuration, so every field is compared, including ones the file can't set."""
    stored = {
        "request": configuration.get("request"),
        "read_space_ids": list(configuration.get("read_space_ids") or []),
        "write_space_ids": list(configuration.get("write_space_ids") or []),
        "destination_space_id": configuration.get("destination_space_id"),
        "retention": configuration.get("retention") or "delete",
        "public_research_queries": list(configuration.get("public_research_queries") or []),
        "cross_space_disclosure": list(configuration.get("cross_space_disclosure") or []),
        "discussion": _stored_discussion(configuration.get("discussion")),
        "timeout_seconds": configuration.get("timeout_seconds", 900),
    }
    if (stored["destination_space_id"] is None and stored["retention"] != "delete"
            and len(stored["write_space_ids"]) == 1):
        stored["destination_space_id"] = stored["write_space_ids"][0]
    return stored


def configuration_changes(desired: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """One live -> new line per field that differs; empty when the stored configurations are equal."""
    wanted, live = stored_configuration(desired), stored_configuration(current)
    return [change_line(name, live[name], wanted[name]) for name in wanted if live[name] != wanted[name]]


def _diff_hosted(plan: Plan, live: LiveState) -> None:
    setup = plan.setup
    for name, declared in setup.hosted_agents.items():
        current = live.setups.get(name)
        desired_now = hosted_configuration(declared, plan.ids)
        reconfigured = False
        if current is None:
            plan.actions.append(Action(
                HOSTED, f"hosted:{name}", "create", f"create hosted {declared['agent']} setup {name!r}",
                tool="agent_configure",
                build=lambda ids, name=name, declared=declared: {
                    "action": "create", "name": name, "agent": declared["agent"],
                    "configuration": hosted_configuration(declared, ids),
                    "idempotency_key": idempotency_key(setup, f"hosted:{name}:create")},
                rebuild_after_delete=lambda ids, generation, name=name, declared=declared: {
                    "action": "create", "name": name, "agent": declared["agent"],
                    "configuration": hosted_configuration(declared, ids),
                    "idempotency_key": idempotency_key(setup, f"hosted:{name}:create:{generation}")},
                record=lambda ids, result, name=name: ids.__setitem__(f"hosted:{name}", result["setup"])))
            reconfigured = True
        else:
            plan.ids[f"hosted:{name}"] = current
            if current.get("agent") != declared["agent"]:
                plan.actions.append(Action(HOSTED, f"hosted:{name}", "conflict",
                                           f"hosted setup {name!r} is a {plain(current.get('agent'))} setup; the file says "
                                           f"{declared['agent']}. Delete it or use a new name"))
                continue
            changes = configuration_changes(desired_now, current.get("configuration") or {})
            if changes:
                live_subscription = current.get("subscription") or {}
                effect = ("O++ turns its enabled continuation off and cancels its running Task, if any, until the owner "
                          "approves it again" if live_subscription.get("enabled")
                          else "O++ cancels its running Task, if any")
                plan.actions.append(Action(
                    HOSTED, f"hosted:{name}", "update", f"update hosted setup {name!r} configuration ({effect})",
                    tool="agent_configure", lines=changes,
                    build=lambda ids, name=name, declared=declared: {
                        "action": "update", "name": name, "agent": declared["agent"],
                        "configuration": hosted_configuration(declared, ids),
                        "setup_id": ids[f"hosted:{name}"]["id"],
                        "expected_revision": ids[f"hosted:{name}"]["revision"],
                        "idempotency_key": idempotency_key(setup, f"hosted:{name}:update")},
                    record=lambda ids, result, name=name: ids.__setitem__(f"hosted:{name}", result["setup"])))
                reconfigured = True

        continuation = declared.get("continuation")
        if continuation is None:
            continue
        subscription = (current or {}).get("subscription") or {}
        if continuation["enabled"]:
            terms = {term: continuation[term] for term in CONTINUATION_TERMS if term in continuation}
            # A configuration change fences the old revision, so the continuation needs enabling again after it.
            if reconfigured or not continuation_matches(subscription, terms):
                _plan_enable(plan, live, name, current, subscription, terms, reconfigured)
        elif current is not None and subscription.get("enabled"):
            _plan_disable(plan, name, current, subscription)


def _live_continuation(current: dict[str, Any] | None, subscription: dict[str, Any]) -> list[str]:
    if current is None:
        return ["  live continuation now: none (the setup is created by opp apply)"]
    if "committed_credits" not in subscription:
        state = "never enabled"
    elif subscription.get("enabled"):
        state = f"enabled, {shown(subscription['committed_credits'])} Credits committed"
    else:
        state = (f"disabled (reason {shown(subscription.get('disabled_reason'))}), "
                 f"{shown(subscription['committed_credits'])} Credits committed")
    return [f"  live continuation now: {state}",
            f"  hosted {plain(current['agent'])} setup {current['name']!r}, id {plain(current['id'])}, "
            f"live revision {plain(current['revision'])}"]


def _price_lines(pricing: dict[str, Any]) -> list[str]:
    presentation = pricing.get("presentation") or {}
    return [f"  live prices on rate card {shown(pricing.get('rate_card_id'))}:",
            f"    model, base Credits per million tokens: {shown(presentation.get('model_base_credits_per_million_tokens'))}",
            f"    web search, base Credits per search:    {shown(presentation.get('web_base_credits_per_search'))}",
            f"    compute, Credits per minute:            {shown(presentation.get('compute_credits_per_minute'))}",
            f"    markup:                                 {shown(pricing.get('markup_percent'))} %",
            f"    compute price includes the markup:      {shown(presentation.get('compute_includes_markup'))}"]


def _plan_enable(plan: Plan, live: LiveState, name: str, current: dict[str, Any] | None,
                 subscription: dict[str, Any], terms: dict[str, Any], reconfigured: bool) -> None:
    key = f"hosted:{name}:continuation"
    live_card = live.pricing.get("rate_card_id")
    if terms["accepted_rate_card"] != live_card:
        plan.actions.append(Action(APPROVALS, key, "blocked",
                                   f"hosted setup {name!r}: rate card {shown(terms['accepted_rate_card'])} is not the live "
                                   f"rate card {shown(live_card)}; review the live prices (opp plan shows them) and "
                                   "update accepted_rate_card in the setup file"))
        return
    committed = subscription.get("committed_credits")
    if committed is not None and Decimal(terms["total_commitment_max_credits"]) < Decimal(committed):
        plan.actions.append(Action(APPROVALS, key, "blocked",
                                   f"hosted setup {name!r} has already committed {plain(committed)} Credits, more than the new "
                                   f"total {terms['total_commitment_max_credits']}, so O++ refuses this enable. To stop "
                                   "spend now, set continuation.enabled: false and run opp approve; otherwise raise "
                                   f"total_commitment_max_credits to at least {committed}"))
        return
    enabled_now = bool(subscription.get("enabled"))
    verb = "CHANGE" if enabled_now and not reconfigured else "ENABLE"
    lines = [f"{verb} hosted continuation of {name!r}", *_live_continuation(current, subscription),
             *(change_line(label, subscription.get(term) if enabled_now else None, terms.get(term))
               for term, label in CONTINUATION_TERMS.items()),
             *_price_lines(live.pricing)]
    if subscription:  # changing it, or enabling it again after a configuration update
        lines.append("  note: this restarts the continuation's schedule: O++ checks at once and re-anchors quiet review")
    if current is not None and not reconfigured:
        lines += ["  live configuration it will run with:",
                  *("    " + line for line in json.dumps(current.get("configuration"), indent=2, sort_keys=True).splitlines())]

    def build(ids: Ids) -> dict[str, Any]:
        live_setup = ids[f"hosted:{name}"]
        return {"action": "enable", "setup_id": live_setup["id"], "expected_revision": live_setup["revision"], **terms,
                "idempotency_key": idempotency_key(plan.setup, f"{key}:enable:{live_setup['id']}:{live_setup['revision']}:"
                                                               f"{json.dumps(terms, sort_keys=True)}")}

    plan.actions.append(Action(
        APPROVALS, key, "approve",
        f"owner approval: {verb.lower()} hosted continuation for {name!r} at {terms['per_task_max_credits']} Credits "
        f"per Task, {terms['total_commitment_max_credits']} total, until {terms['expires_at']}",
        tool="agent_configure", build=build, lines=lines, waits_for_apply=reconfigured))


def _plan_disable(plan: Plan, name: str, current: dict[str, Any], subscription: dict[str, Any]) -> None:
    key = f"hosted:{name}:continuation"

    def build(ids: Ids) -> dict[str, Any]:
        live_setup = ids[f"hosted:{name}"]
        return {"action": "disable", "setup_id": live_setup["id"], "expected_revision": live_setup["revision"],
                "idempotency_key": idempotency_key(plan.setup, f"{key}:disable:{live_setup['id']}:{live_setup['revision']}")}

    plan.actions.append(Action(APPROVALS, key, "approve", f"owner approval: disable hosted continuation for {name!r}",
                               tool="agent_configure", build=build,
                               lines=[f"DISABLE hosted continuation of {name!r}", *_live_continuation(current, subscription),
                                      "  note: disabling also cancels the continuation's running Task, if there is one"]))


def _diff_agents(plan: Plan, live: LiveState) -> None:
    for name, agent in plan.setup.agents.items():
        signed_in_as = live.registrations.get(name)
        declared = agent.get("registration_id")
        if _registration_conflict(plan, name, signed_in_as, declared):
            continue
        if agent.get("follows"):
            if signed_in_as is None:  # the agent sets them itself, under its own sign-in
                plan.actions.append(Action(FOLLOWS, f"agent:{name}", "info",
                                           f"follows left for the agent: {name!r} isn't signed in here, so it runs "
                                           f"`opp apply --as-agent {plain(name)} <setup file>` under its own sign-in, "
                                           "with the same --var values"))
            else:
                _diff_follows(plan, live, name, agent)
        for event in agent.get("events", []):
            plan.actions.append(Action(FOLLOWS, f"event:{name}:{event}", "info",
                                       f"agent {name!r} subscribes to {event} when `opp agent run` starts"))
        if "grant" in agent:
            _diff_grant(plan, live, name, declared, agent["grant"])


def _diff_follows(plan: Plan, live: LiveState, name: str, agent: dict[str, Any]) -> None:
    current = live.follows.get(name, set())
    for target in agent.get("follows", []):
        space_key, channel_key = target["space"], target.get("channel")
        space_id = plan.ids.get(f"space:{space_key}")
        channel_id = (channel_key if channel_key == "general"
                      else plan.ids.get(f"channel:{space_key}:{channel_key}") if channel_key else None)
        if space_id and (channel_key is None or channel_id) and (space_id, channel_id) in current:
            continue
        where = f"{space_key}/{channel_key}" if channel_key else space_key

        def build(ids: Ids, space_key: str = space_key, channel_key: str | None = channel_key) -> dict[str, Any]:
            if channel_key is None:
                target_arg: dict[str, Any] = {"level": "space"}
            else:
                resolved = "general" if channel_key == "general" else ids[f"channel:{space_key}:{channel_key}"]
                target_arg = {"level": "channel", "channel_id": resolved}
            return {"space_id": ids[f"space:{space_key}"], "target": target_arg, "following": True}

        plan.actions.append(Action(FOLLOWS, f"follow:{name}:{where}", "follow", f"agent {name!r} follows {where}",
                                   actor=name, tool="space_set_follow", build=build))


def grant_state(current: Mapping[str, Any] | None) -> tuple[Any, ...]:
    """What the owner was shown of a live grant, to compare again just before sending."""
    if not current:
        return ("none",)
    return (bool(current.get("active")), current.get("per_task_max_credits"), current.get("monthly_commitment_max_credits"))


def _grant_live(current: dict[str, Any] | None, term: str) -> str:
    if not current:
        return "none"
    return repr(current[term]) if current.get("active") else "revoked"


def _diff_grant(plan: Plan, live: LiveState, name: str, registration: str | None,
                desired: dict[str, Any] | None) -> None:
    if registration is None:  # the schema requires it with a grant; kept so a hand-built Setup can't slip through
        plan.actions.append(Action(APPROVALS, f"grant:{name}", "blocked",
                                   f"agents.{name} has a grant but no registration_id; add the registration the agent "
                                   "reports (`opp agent login` prints it) to the setup file"))
        return
    current = live.grants.get(registration)
    active = bool(current and current.get("active"))
    if desired is None and not active:
        return
    if desired is not None and grant_matches(current, desired["per_task_max_credits"],
                                             desired["monthly_commitment_max_credits"]):
        return
    who = f"linked agent {name!r}, registration {registration} (named in the setup file)"
    committed = f"  {'committed this month:':<28}{shown(current.get('committed_credits')) if current else 'none'}"
    seen = grant_state(current)

    def recheck(owner: OppTools) -> bool:
        return grant_state(next((g for g in owner.iter_agent_grant_list() if g["registration_id"] == registration),
                                None)) == seen

    def wanted(term: str) -> str:
        return "revoked" if desired is None else repr(desired[term])

    lines = [f"{'REVOKE' if desired is None else 'SET'} the spending grant of {who}",
             *(f"  {label + ':':<28}{_grant_live(current, term)} -> {wanted(term)}"
               for term, label in (("per_task_max_credits", "per-Task maximum"),
                                   ("monthly_commitment_max_credits", "monthly commitment ceiling"))),
             committed]
    if desired is None:
        plan.actions.append(Action(
            APPROVALS, f"grant:{name}", "approve", f"owner approval: revoke agent {name!r}'s spending grant",
            tool="agent_grant_revoke", build=lambda ids: {"registration_id": registration}, lines=lines,
            recheck=recheck))
        return
    arguments = {"registration_id": registration, **desired}
    plan.actions.append(Action(
        APPROVALS, f"grant:{name}", "approve",
        f"owner approval: agent {name!r} spending grant {desired['per_task_max_credits']} Credits per Task, "
        f"{desired['monthly_commitment_max_credits']} per month",
        tool="agent_grant_set", build=lambda ids: dict(arguments), lines=lines, recheck=recheck))


# ---------------------------------------------------------------- output

_MARKS = {"create": "+", "update": "~", "follow": "+", "ensure": "?", "approve": "!", "conflict": "x",
          "blocked": "-", "drift": "~", "info": " "}


def context(setup: Setup, server: str) -> str:
    """What every command prints first: where it acts, and which --var names went into the file."""
    # One line per (name, path), so every place a value lands is shown; the server is named again at the end.
    filled = [f"From --var:  {name} -> {plain(path)}" for name, paths in setup.variables.items() for path in paths]
    return "\n".join([f"O++ server:  {plain(server)}", *(filled or ["From --var:  none"])])


def render(plan: Plan, server: str | None = None) -> str:
    setup = plan.setup
    lines = [f"opp plan: {plain(setup.data.get('environment', 'setup'))} (setup {setup.digest[:12]})"]
    for action in plan.ordered():
        lines.append(f"  {_MARKS.get(action.op, '?')} {action.summary}")
        detail = action.lines[1:] if action.op == "approve" else action.lines  # an approval's first line is its heading
        lines += [f"      {line}" for line in detail]
    changes, approvals = plan.changes, plan.approvals
    if plan.conflicts:
        lines.append(f"{len(plan.conflicts)} conflict(s): apply will not run until the file or the server is fixed.")
    if plan.blocked:
        lines.append(f"{len(plan.blocked)} change(s) can't be resolved yet: see the lines marked '-'.")
    if not changes:
        lines.append("No changes.")
    else:
        lines.append(f"{len(changes) - len(approvals)} change(s) to apply, {len(approvals)} for the owner to approve "
                     "with opp approve.")
    if server is not None:  # named again where the owner reads the outcome, after any long body
        lines[-1] += f" O++ server: {plain(server)}"
    return "\n".join(lines)
