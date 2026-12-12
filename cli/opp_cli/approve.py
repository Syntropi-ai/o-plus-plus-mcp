"""`opp approve <setup file>`: the account owner sends grant and spending changes from their own terminal.

This is the "outside chat" step. It runs only on an interactive terminal,
signed in as the person who owns the account (O++ refuses these tools to
linked agents with person_required). It builds the same plan as `opp plan`,
live and as the owner, and never opens an agent credential: a grant goes to the
registration the setup file names. The protection is the display: before each
change it shows the server and the signed-in owner once, then every term's live
value and new value, committed Credits, the agent's name and registration, and
for a hosted continuation the live prices, configuration and side effects. On
the typed word "approve" it sends exactly what it showed. A grant is read again
just before sending and refused if it moved; a hosted change carries the
setup's live revision, so O++ refuses it if the setup moved.

The server comes only from --server or OPP_SERVER, never from the setup file,
so a file can't point the owner's sign-in at another environment.

Security limit: this protects the owner only from agents that cannot read the
owner's opp config directory. The owner's sign-in from `opp login` is stored
there, so an agent running as the same OS user can read it and call these
tools as the person, without `opp approve`. Run `opp login` and `opp approve`
as a separate OS user, or on a separate device, from your agents.
"""

from __future__ import annotations

import sys
from typing import Callable, TextIO

from ._client import InputValidationError, OppError, OppTools, check_arguments
from .apply import EXIT_APPROVALS_PENDING, EXIT_ERROR, EXIT_OK
from .display import plain
from .plan import APPROVALS, OwnerOnly, Sessions, build_plan, context
from .setup_file import Setup

CONFIRM_WORD = "approve"
SUBSCRIPTION_BUSY = "agent_subscription_busy"


def owner_identity(owner: OppTools) -> str:
    """Who the owner sign-in is, as O++ reports it: the owner of the Personal Space."""
    personal = next((s for s in owner.iter_space_list(scope="private") if s.get("personal")), None)
    if personal is None:
        return "unknown (no Personal Space found)"
    me = next((m for m in owner.iter_space_list_members(space_id=personal["space_id"]) if m.get("role") == "owner"), None)
    if me is None:
        return "unknown"
    return " ".join(part for part in (repr(me.get("name")) if me.get("name") else "",
                                      f"<{plain(me.get('email'))}>" if me.get("email") else "") if part) \
        or plain(me["human_owner_id"])


def approve(setup: Setup, sessions: Sessions, server: str, ask: Callable[[str], str] = input,
            out: TextIO | None = None, interactive: bool | None = None) -> int:
    out = out or sys.stdout
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        print("opp approve runs only in the account owner's own interactive terminal.", file=out)
        return EXIT_ERROR
    owner = sessions.owner()
    print(context(setup, server), file=out)
    print(f"Signed in as {owner_identity(owner)}", file=out)
    plan = build_plan(setup, OwnerOnly(sessions))
    if plan.conflicts:
        for action in plan.conflicts:
            print(f"x {action.summary}", file=out)
        print("Nothing was sent: fix the conflicts above.", file=out)
        return EXIT_ERROR
    failed = skipped = 0
    for action in plan.blocked:
        if action.phase == APPROVALS:  # follows are the agents' business, not the owner's
            failed += 1
            print(f"\n  x not resolved: {action.summary}", file=out)
    for action in plan.approvals:
        print("", file=out)
        for line in action.lines:
            print(f"  {line}", file=out)
        if action.waits_for_apply:
            failed += 1
            print("    x not sent: the setup's configuration isn't on O++ yet; run opp apply, then opp approve", file=out)
            continue
        assert action.tool is not None and action.build is not None
        arguments = action.build(plan.ids)
        try:
            check_arguments(action.tool, arguments)
        except InputValidationError as error:
            failed += 1
            print(f"    x not sent: {plain(error)}", file=out)
            continue
        try:
            answer = ask(f'    Type "{CONFIRM_WORD}" to send exactly this to {plain(server)}, anything else to skip: ').strip()
        except (EOFError, KeyboardInterrupt):  # Ctrl-D or Ctrl-C: skip this one and everything after it
            answer = None
        if answer is None:
            print("\n    skipped, with every change after it", file=out)
            skipped += len(plan.approvals) - plan.approvals.index(action)
            break
        if answer != CONFIRM_WORD:
            skipped += 1
            print("    skipped", file=out)
            continue
        try:
            if action.recheck is not None and not action.recheck(owner):
                failed += 1
                print("    x not sent: the live grant changed after it was shown; run opp approve again", file=out)
                continue
            getattr(owner, action.tool)(**arguments)
        except OppError as error:  # an expired sign-in, a refusal or a lost connection fails this change only
            failed += 1
            if error.code == SUBSCRIPTION_BUSY:
                print("    x refused by O++: this hosted continuation's current Task is still running; stop that "
                      "Task first, then run opp approve again", file=out)
            else:
                print(f"    x refused by O++: {plain(error.code)}: {plain(error.message)}", file=out)
            continue
        print("    approved and sent", file=out)
    if not plan.approvals and not failed:
        print("Nothing for the owner to approve: grants and spending already match the setup file.", file=out)
    if skipped:
        print(f"{skipped} change(s) skipped; they are still waiting for the owner's approval.", file=out)
    return EXIT_ERROR if failed else EXIT_APPROVALS_PENDING if skipped else EXIT_OK
